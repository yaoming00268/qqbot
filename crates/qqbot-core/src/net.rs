//! Lightweight loopback TCP, HTTP/1.1, and RFC 6455 WebSocket primitives.
//!
//! Built solely on `tokio` + `base64` + `url` + an embedded 60-line RFC 3174 SHA-1
//! (tested against the RFC 6455 handshake vector) so the workspace stays 100%
//! offline-buildable without uncached HTTP/WS mega-crates.

use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use std::io::{self, BufRead, BufReader as StdBufReader, Read, Write as StdWrite};
use std::net::{SocketAddr, TcpStream as StdTcpStream, ToSocketAddrs};
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::TcpStream;
use url::Url;

/// Rejects CR, LF, and NUL bytes in HTTP methods, paths, hosts, header names, and values.
pub fn validate_http_component(label: &str, value: &str) -> io::Result<()> {
    if value.bytes().any(|b| matches!(b, b'\r' | b'\n' | b'\0')) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("HTTP {label} contains forbidden control characters (CR/LF/NUL)"),
        ));
    }
    Ok(())
}

fn validate_http_url(url_str: &str) -> io::Result<(Url, String, u16, String, String)> {
    let parsed = Url::parse(url_str).map_err(|e| io::Error::new(io::ErrorKind::InvalidInput, e))?;
    match parsed.scheme() {
        "http" => {}
        "https" => {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                "native HTTP client supports http:// only; https:// requires TLS",
            ));
        }
        other => {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                format!("unsupported HTTP URL scheme: {other}://"),
            ));
        }
    }
    let host = parsed
        .host_str()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "missing host"))?
        .to_string();
    validate_http_component("host", &host)?;
    let port = parsed.port_or_known_default().unwrap_or(80);
    let raw_path = if parsed.path().is_empty() {
        "/"
    } else {
        parsed.path()
    };
    let path = if let Some(q) = parsed.query() {
        format!("{raw_path}?{q}")
    } else {
        raw_path.to_string()
    };
    validate_http_component("path", &path)?;
    let addr = if host.contains(':') && !host.starts_with('[') {
        format!("[{host}]:{port}")
    } else {
        format!("{host}:{port}")
    };
    Ok((parsed, host, port, path, addr))
}

struct ParsedHeaders {
    status: u16,
    chunked: bool,
    content_length: Option<usize>,
}

fn parse_response_headers(head_lines: &[String]) -> io::Result<ParsedHeaders> {
    let status = head_lines
        .first()
        .and_then(|l| l.split_whitespace().nth(1))
        .and_then(|c| c.parse::<u16>().ok())
        .unwrap_or(0);
    if status == 0 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "missing or invalid HTTP status line",
        ));
    }
    let mut chunked = false;
    let mut content_length: Option<usize> = None;
    for line in head_lines.iter().skip(1) {
        if let Some((k, v)) = line.split_once(':') {
            let key = k.trim();
            let val = v.trim();
            if key.eq_ignore_ascii_case("transfer-encoding")
                && val.to_ascii_lowercase().contains("chunked")
            {
                chunked = true;
            } else if key.eq_ignore_ascii_case("content-length") {
                if let Ok(len) = val.parse::<usize>() {
                    content_length = Some(len);
                }
            }
        }
    }
    Ok(ParsedHeaders {
        status,
        chunked,
        content_length,
    })
}

async fn read_http_response_async(
    stream: TcpStream,
    max_bytes: usize,
) -> io::Result<(u16, Vec<u8>)> {
    let mut reader = BufReader::new(stream);
    let mut head_lines = Vec::new();
    let mut head_bytes = 0usize;
    loop {
        let mut line = String::new();
        let n = reader.read_line(&mut line).await?;
        if n == 0 {
            break;
        }
        head_bytes = head_bytes.saturating_add(n);
        if head_bytes > 64 * 1024 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "HTTP response headers exceed 64 KiB",
            ));
        }
        let trimmed = line.trim_end_matches(['\r', '\n']);
        if trimmed.is_empty() {
            break;
        }
        head_lines.push(trimmed.to_string());
    }
    if head_lines.is_empty() {
        return Err(io::Error::new(
            io::ErrorKind::UnexpectedEof,
            "empty HTTP response",
        ));
    }
    let meta = parse_response_headers(&head_lines)?;
    if meta.chunked {
        let mut out = Vec::new();
        loop {
            let mut size_line = String::new();
            let n = reader.read_line(&mut size_line).await?;
            if n == 0 {
                break;
            }
            let hex_len = size_line.trim().split(';').next().unwrap_or("0").trim();
            let chunk_len = usize::from_str_radix(hex_len, 16).map_err(|_| {
                io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("invalid HTTP chunk size: {hex_len}"),
                )
            })?;
            if chunk_len == 0 {
                break;
            }
            if out.len().saturating_add(chunk_len) > max_bytes {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "chunked HTTP body exceeds maximum size",
                ));
            }
            let mut buf = vec![0u8; chunk_len];
            reader.read_exact(&mut buf).await?;
            out.extend_from_slice(&buf);
            let mut crlf = String::new();
            let _ = reader.read_line(&mut crlf).await;
        }
        return Ok((meta.status, out));
    }
    if let Some(len) = meta.content_length {
        if len > max_bytes {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "HTTP Content-Length exceeds maximum size",
            ));
        }
        let mut body = vec![0u8; len];
        reader.read_exact(&mut body).await?;
        return Ok((meta.status, body));
    }
    let mut body = Vec::new();
    reader
        .take((max_bytes + 1) as u64)
        .read_to_end(&mut body)
        .await?;
    if body.len() > max_bytes {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "HTTP response body exceeds maximum size",
        ));
    }
    Ok((meta.status, body))
}

/// Synchronously reads an HTTP/1.1 response (handling `Transfer-Encoding: chunked`, `Content-Length`, and bounded EOF).
pub fn read_http_response_sync(
    stream: &mut std::net::TcpStream,
    max_bytes: usize,
) -> io::Result<(u16, Vec<u8>)> {
    let mut reader = StdBufReader::new(stream);
    let mut head_lines = Vec::new();
    let mut head_bytes = 0usize;
    loop {
        let mut line = String::new();
        let n = reader.read_line(&mut line)?;
        if n == 0 {
            break;
        }
        head_bytes = head_bytes.saturating_add(n);
        if head_bytes > 64 * 1024 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "HTTP response headers exceed 64 KiB",
            ));
        }
        let trimmed = line.trim_end_matches(['\r', '\n']);
        if trimmed.is_empty() {
            break;
        }
        head_lines.push(trimmed.to_string());
    }
    if head_lines.is_empty() {
        return Err(io::Error::new(
            io::ErrorKind::UnexpectedEof,
            "empty HTTP response",
        ));
    }
    let meta = parse_response_headers(&head_lines)?;
    if meta.chunked {
        let mut out = Vec::new();
        loop {
            let mut size_line = String::new();
            let n = reader.read_line(&mut size_line)?;
            if n == 0 {
                break;
            }
            let hex_len = size_line.trim().split(';').next().unwrap_or("0").trim();
            let chunk_len = usize::from_str_radix(hex_len, 16).map_err(|_| {
                io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("invalid HTTP chunk size: {hex_len}"),
                )
            })?;
            if chunk_len == 0 {
                break;
            }
            if out.len().saturating_add(chunk_len) > max_bytes {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "chunked HTTP body exceeds maximum size",
                ));
            }
            let mut buf = vec![0u8; chunk_len];
            reader.read_exact(&mut buf)?;
            out.extend_from_slice(&buf);
            let mut crlf = String::new();
            let _ = reader.read_line(&mut crlf);
        }
        return Ok((meta.status, out));
    }
    if let Some(len) = meta.content_length {
        if len > max_bytes {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "HTTP Content-Length exceeds maximum size",
            ));
        }
        let mut body = vec![0u8; len];
        reader.read_exact(&mut body)?;
        return Ok((meta.status, body));
    }
    let mut body = Vec::new();
    reader.take((max_bytes + 1) as u64).read_to_end(&mut body)?;
    if body.len() > max_bytes {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "HTTP response body exceeds maximum size",
        ));
    }
    Ok((meta.status, body))
}

/// Parses host and port from a `ws://`, `wss://`, `http://`, or `https://` URL.
pub fn parse_endpoint_host_port(raw_url: &str, default_port: u16) -> (String, u16) {
    if let Ok(parsed) = Url::parse(raw_url) {
        let host = parsed.host_str().unwrap_or("127.0.0.1").to_string();
        let port = parsed
            .port()
            .or_else(|| parsed.port_or_known_default())
            .unwrap_or(default_port);
        return (host, port);
    }
    ("127.0.0.1".to_string(), default_port)
}

/// Checks if a local or remote TCP `host:port` is accepting connections.
pub async fn probe_tcp(host: &str, port: u16, timeout: Duration) -> bool {
    let target = if host.contains(':') && !host.starts_with('[') {
        format!("[{host}]:{port}")
    } else {
        format!("{host}:{port}")
    };
    tokio::time::timeout(timeout, TcpStream::connect(&target))
        .await
        .map(|r| r.is_ok())
        .unwrap_or(false)
}

/// Checks TCP port synchronously with bounded timeout (used by CLI/Studio workers).
pub fn probe_tcp_blocking(host: &str, port: u16, timeout: Duration) -> bool {
    let ip_host = match host {
        "localhost" => "127.0.0.1",
        other => other,
    };
    let addr_str = if ip_host.contains(':') && !ip_host.starts_with('[') {
        format!("[{ip_host}]:{port}")
    } else {
        format!("{ip_host}:{port}")
    };
    let Ok(addr) = addr_str.parse::<SocketAddr>() else {
        return false;
    };
    std::net::TcpStream::connect_timeout(&addr, timeout).is_ok()
}

/// Minimal HTTP/1.1 GET probe against loopback or literal `http://` URLs.
pub async fn http_get_text(
    url_str: &str,
    bearer: Option<&str>,
    timeout: Duration,
) -> io::Result<(u16, String)> {
    let (_parsed, host, port, path, addr) = validate_http_url(url_str)?;
    if let Some(tok) = bearer {
        validate_http_component("bearer token", tok)?;
    }
    let bearer_owned = bearer.map(str::to_string);

    tokio::time::timeout(timeout, async move {
        let mut stream = TcpStream::connect(&addr).await?;
        let mut req = format!(
            "GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\nAccept: application/json\r\n"
        );
        if let Some(tok) = bearer_owned {
            if !tok.is_empty() {
                req.push_str(&format!("Authorization: Bearer {tok}\r\n"));
            }
        }
        req.push_str("\r\n");
        stream.write_all(req.as_bytes()).await?;
        let (status, raw) = read_http_response_async(stream, 256 * 1024).await?;
        Ok((status, String::from_utf8_lossy(&raw).into_owned()))
    })
    .await
    .map_err(|_| io::Error::new(io::ErrorKind::TimedOut, "http_get timeout"))?
}

/// Generic HTTP/1.1 JSON request helper for loopback bridges (supports custom headers & body).
pub async fn http_request_json(
    method: &str,
    url_str: &str,
    headers: &[(&str, &str)],
    body: Option<&serde_json::Value>,
    timeout: Duration,
) -> io::Result<(u16, String)> {
    let method_owned = method.trim().to_ascii_uppercase();
    validate_http_component("method", &method_owned)?;
    if method_owned.is_empty() || method_owned.contains(char::is_whitespace) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid HTTP method",
        ));
    }
    let (_parsed, host, port, path, addr) = validate_http_url(url_str)?;
    let mut extra_headers: Vec<(String, String)> = Vec::with_capacity(headers.len());
    for (k, v) in headers {
        validate_http_component("header name", k)?;
        validate_http_component("header value", v)?;
        if k.trim().is_empty() || k.contains(':') || k.contains(char::is_whitespace) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid HTTP header name",
            ));
        }
        extra_headers.push((k.trim().to_string(), v.to_string()));
    }
    let body_bytes = match body {
        Some(v) => {
            serde_json::to_vec(v).map_err(|e| io::Error::new(io::ErrorKind::InvalidInput, e))?
        }
        None => Vec::new(),
    };

    tokio::time::timeout(timeout, async move {
        let mut stream = TcpStream::connect(&addr).await?;
        let mut req = format!(
            "{method_owned} {path} HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\nAccept: application/json\r\n"
        );
        for (k, v) in extra_headers {
            if !v.is_empty() {
                req.push_str(&format!("{k}: {v}\r\n"));
            }
        }
        if !body_bytes.is_empty() || matches!(method_owned.as_str(), "POST" | "PUT" | "PATCH") {
            req.push_str(&format!(
                "Content-Type: application/json\r\nContent-Length: {}\r\n",
                body_bytes.len()
            ));
        }
        req.push_str("\r\n");
        stream.write_all(req.as_bytes()).await?;
        if !body_bytes.is_empty() {
            stream.write_all(&body_bytes).await?;
        }
        let (status, raw) = read_http_response_async(stream, 4 * 1024 * 1024).await?;
        Ok((status, String::from_utf8_lossy(&raw).into_owned()))
    })
    .await
    .map_err(|_| io::Error::new(io::ErrorKind::TimedOut, "http_request_json timeout"))?
}

/// Computes RFC 6455 `Sec-WebSocket-Accept` from the client nonce.
pub fn websocket_accept_key(client_key: &str) -> String {
    const GUID: &str = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";
    let mut input = String::with_capacity(client_key.len() + GUID.len());
    input.push_str(client_key.trim());
    input.push_str(GUID);
    let digest = sha1(input.as_bytes());
    BASE64.encode(digest)
}

/// Probes an unencrypted `ws://` OneBot v11 endpoint via RFC 6455 upgrade handshake.
pub async fn probe_onebot_ws(
    ws_url: &str,
    access_token: Option<&str>,
    timeout: Duration,
) -> io::Result<String> {
    let parsed = Url::parse(ws_url).map_err(|e| io::Error::new(io::ErrorKind::InvalidInput, e))?;
    if parsed.scheme() != "ws" {
        return Err(io::Error::new(
            io::ErrorKind::Unsupported,
            format!("native probe supports ws://, got {}://", parsed.scheme()),
        ));
    }
    let host = parsed
        .host_str()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "missing ws host"))?
        .to_string();
    validate_http_component("ws host", &host)?;
    let port = parsed.port().unwrap_or(80);
    let raw_path = if parsed.path().is_empty() {
        "/"
    } else {
        parsed.path()
    };
    let path = if let Some(q) = parsed.query() {
        format!("{raw_path}?{q}")
    } else {
        raw_path.to_string()
    };
    validate_http_component("ws path", &path)?;
    if let Some(tok) = access_token {
        validate_http_component("ws access_token", tok)?;
    }
    let target = if host.contains(':') && !host.starts_with('[') {
        format!("[{host}]:{port}")
    } else {
        format!("{host}:{port}")
    };
    let nonce = BASE64.encode(crate::crypto_random_bytes(16));
    let expected_accept = websocket_accept_key(&nonce);
    let tok_owned = access_token.map(str::to_string);

    tokio::time::timeout(timeout, async move {
        let stream = TcpStream::connect(&target).await?;
        let mut reader = BufReader::new(stream);
        let mut req = format!(
            "GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {nonce}\r\nSec-WebSocket-Version: 13\r\n"
        );
        if let Some(tok) = tok_owned {
            if !tok.is_empty() {
                req.push_str(&format!("Authorization: Bearer {tok}\r\n"));
            }
        }
        req.push_str("\r\n");
        reader.get_mut().write_all(req.as_bytes()).await?;

        let mut status_line = String::new();
        reader.read_line(&mut status_line).await?;
        if !status_line.contains(" 101 ") {
            return Err(io::Error::new(
                io::ErrorKind::ConnectionRefused,
                format!("unexpected WS status: {}", status_line.trim()),
            ));
        }

        let mut accept_ok = false;
        loop {
            let mut line = String::new();
            let n = reader.read_line(&mut line).await?;
            if n == 0 || line == "\r\n" || line == "\n" {
                break;
            }
            if let Some((k, v)) = line.split_once(':') {
                if k.trim().eq_ignore_ascii_case("sec-websocket-accept") {
                    accept_ok = v.trim() == expected_accept;
                }
            }
        }
        if !accept_ok {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "invalid Sec-WebSocket-Accept header",
            ));
        }
        // Send polite RFC 6455 masked Close frame (opcode 0x8, empty payload).
        let _ = reader.get_mut().write_all(&[0x88, 0x80, 0, 0, 0, 0]).await;
        Ok("ws_handshake_101_ok".to_string())
    })
    .await
    .map_err(|_| io::Error::new(io::ErrorKind::TimedOut, "ws probe timeout"))?
}

fn write_ws_masked_frame_sync(
    stream: &mut StdTcpStream,
    opcode: u8,
    payload: &[u8],
) -> io::Result<()> {
    let mask = crate::crypto_random_bytes(4);
    let mut header = Vec::with_capacity(14);
    header.push(0x80 | (opcode & 0x0F));
    let len = payload.len();
    if len < 126 {
        header.push(0x80 | (len as u8));
    } else if len <= 65535 {
        header.push(0x80 | 126);
        header.extend_from_slice(&(len as u16).to_be_bytes());
    } else {
        header.push(0x80 | 127);
        header.extend_from_slice(&(len as u64).to_be_bytes());
    }
    header.extend_from_slice(&mask);
    stream.write_all(&header)?;
    let mut masked = Vec::with_capacity(len);
    for (i, &b) in payload.iter().enumerate() {
        masked.push(b ^ mask[i & 3]);
    }
    stream.write_all(&masked)?;
    stream.flush()
}

fn read_ws_frame_sync<R: Read>(reader: &mut R, max_bytes: usize) -> io::Result<(bool, u8, Vec<u8>)> {
    let mut head = [0u8; 2];
    reader.read_exact(&mut head)?;
    let fin = (head[0] & 0x80) != 0;
    let opcode = head[0] & 0x0F;
    let masked = (head[1] & 0x80) != 0;
    let mut len = (head[1] & 0x7F) as usize;
    if len == 126 {
        let mut ext = [0u8; 2];
        reader.read_exact(&mut ext)?;
        len = u16::from_be_bytes(ext) as usize;
    } else if len == 127 {
        let mut ext = [0u8; 8];
        reader.read_exact(&mut ext)?;
        len = u64::from_be_bytes(ext) as usize;
    }
    if len > max_bytes {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("WS frame exceeds {max_bytes} bytes"),
        ));
    }
    let mut mask = [0u8; 4];
    if masked {
        reader.read_exact(&mut mask)?;
    }
    let mut payload = vec![0u8; len];
    if len > 0 {
        reader.read_exact(&mut payload)?;
    }
    if masked {
        for (i, b) in payload.iter_mut().enumerate() {
            *b ^= mask[i & 3];
        }
    }
    Ok((fin, opcode, payload))
}

fn resolve_ws_socket_addr(host: &str, port: u16) -> io::Result<SocketAddr> {
    if host == "localhost" {
        return format!("127.0.0.1:{port}")
            .parse()
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidInput, format!("invalid addr: {e}")));
    }
    let addr_str = if host.contains(':') && !host.starts_with('[') {
        format!("[{host}]:{port}")
    } else {
        format!("{host}:{port}")
    };
    if let Ok(addr) = addr_str.parse::<SocketAddr>() {
        return Ok(addr);
    }
    addr_str
        .to_socket_addrs()?
        .next()
        .ok_or_else(|| io::Error::new(io::ErrorKind::AddrNotAvailable, format!("cannot resolve {addr_str}")))
}

/// Synchronous, zero-Tokio OneBot v11 WebSocket JSON-RPC call (`ws://...`).
///
/// Opens an RFC 6455 WebSocket connection (preserving URL query parameters such as
/// `?access_token=...`), sends `{action, params, echo}`, reassembles fragmented frames,
/// skips unrelated push events (heartbeats/messages), replies to Pings, and returns the
/// matching echo JSON response in single-digit milliseconds.
pub fn onebot_ws_call_blocking(
    ws_url: &str,
    access_token: Option<&str>,
    action: &str,
    params: &serde_json::Value,
    timeout: Duration,
) -> io::Result<serde_json::Value> {
    let parsed = Url::parse(ws_url).map_err(|e| io::Error::new(io::ErrorKind::InvalidInput, e))?;
    if parsed.scheme() != "ws" {
        return Err(io::Error::new(
            io::ErrorKind::Unsupported,
            format!("onebot_ws_call supports ws:// only, got {}://", parsed.scheme()),
        ));
    }
    let host = parsed
        .host_str()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "missing ws host"))?;
    validate_http_component("ws host", host)?;
    let port = parsed.port().unwrap_or(80);
    let raw_path = if parsed.path().is_empty() {
        "/"
    } else {
        parsed.path()
    };
    let path = if let Some(q) = parsed.query() {
        format!("{raw_path}?{q}")
    } else {
        raw_path.to_string()
    };
    validate_http_component("ws path", &path)?;
    if let Some(tok) = access_token {
        validate_http_component("ws access_token", tok)?;
    }

    let addr = resolve_ws_socket_addr(host, port)?;
    let deadline = std::time::Instant::now() + timeout;
    let connect_timeout = timeout.min(Duration::from_secs(4));
    let mut stream = StdTcpStream::connect_timeout(&addr, connect_timeout)?;
    let _ = stream.set_nodelay(true);
    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));

    let nonce = BASE64.encode(crate::crypto_random_bytes(16));
    let expected_accept = websocket_accept_key(&nonce);
    let mut req = format!(
        "GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {nonce}\r\nSec-WebSocket-Version: 13\r\n"
    );
    if let Some(tok) = access_token {
        if !tok.is_empty() {
            req.push_str(&format!("Authorization: Bearer {tok}\r\n"));
        }
    }
    req.push_str("\r\n");
    stream.write_all(req.as_bytes())?;
    stream.flush()?;

    let mut reader = StdBufReader::new(stream.try_clone()?);
    let mut status_line = String::new();
    reader.read_line(&mut status_line)?;
    if !status_line.contains(" 101 ") {
        return Err(io::Error::new(
            io::ErrorKind::ConnectionRefused,
            format!("unexpected WS status: {}", status_line.trim()),
        ));
    }
    let mut accept_ok = false;
    loop {
        let mut line = String::new();
        let n = reader.read_line(&mut line)?;
        if n == 0 || line == "\r\n" || line == "\n" {
            break;
        }
        if let Some((k, v)) = line.split_once(':') {
            if k.trim().eq_ignore_ascii_case("sec-websocket-accept") {
                accept_ok = v.trim() == expected_accept;
            }
        }
    }
    if !accept_ok {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid Sec-WebSocket-Accept header",
        ));
    }

    let echo = format!("qqcli_{}", hex::encode(crate::crypto_random_bytes(6)));
    let payload = serde_json::json!({
        "action": action,
        "params": params,
        "echo": echo,
    })
    .to_string();
    write_ws_masked_frame_sync(&mut stream, 0x1, payload.as_bytes())?;

    const MAX_MSG_BYTES: usize = 8 * 1024 * 1024;
    let mut frag_buf: Option<Vec<u8>> = None;

    loop {
        let now = std::time::Instant::now();
        if now >= deadline {
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                format!("OneBot action '{action}' timed out"),
            ));
        }
        let remaining = deadline.saturating_duration_since(now);
        let _ = reader.get_ref().set_read_timeout(Some(remaining));

        let (fin, opcode, data) = read_ws_frame_sync(&mut reader, MAX_MSG_BYTES)?;
        match opcode {
            0x1 => {
                if fin {
                    frag_buf = None;
                    if let Ok(val) = serde_json::from_slice::<serde_json::Value>(&data) {
                        if val.get("echo").and_then(|v| v.as_str()) == Some(echo.as_str()) {
                            let _ = write_ws_masked_frame_sync(&mut stream, 0x8, &[]);
                            return Ok(val);
                        }
                    }
                } else {
                    frag_buf = Some(data);
                }
            }
            0x0 => {
                if let Some(ref mut buf) = frag_buf {
                    if buf.len().saturating_add(data.len()) > MAX_MSG_BYTES {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidData,
                            format!("Fragmented WS message exceeds {MAX_MSG_BYTES} bytes"),
                        ));
                    }
                    buf.extend_from_slice(&data);
                    if fin {
                        let complete = frag_buf.take().unwrap_or_default();
                        if let Ok(val) = serde_json::from_slice::<serde_json::Value>(&complete) {
                            if val.get("echo").and_then(|v| v.as_str()) == Some(echo.as_str()) {
                                let _ = write_ws_masked_frame_sync(&mut stream, 0x8, &[]);
                                return Ok(val);
                            }
                        }
                    }
                }
            }
            0x9 => {
                let _ = write_ws_masked_frame_sync(&mut stream, 0xA, &data);
            }
            0x8 => {
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "OneBot WS closed before echo response",
                ));
            }
            _ => {}
        }
    }
}

/// Pure-Rust SHA-1 (RFC 3174) used solely for RFC 6455 WebSocket handshake validation.
pub fn sha1(data: &[u8]) -> [u8; 20] {
    let mut h0: u32 = 0x67452301;
    let mut h1: u32 = 0xEFCDAB89;
    let mut h2: u32 = 0x98BADCFE;
    let mut h3: u32 = 0x10325476;
    let mut h4: u32 = 0xC3D2E1F0;

    let bit_len = (data.len() as u64).wrapping_mul(8);
    let mut msg = data.to_vec();
    msg.push(0x80);
    while (msg.len() % 64) != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&bit_len.to_be_bytes());

    for chunk in msg.as_chunks::<64>().0 {
        let mut w = [0u32; 80];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([
                chunk[i * 4],
                chunk[i * 4 + 1],
                chunk[i * 4 + 2],
                chunk[i * 4 + 3],
            ]);
        }
        for i in 16..80 {
            w[i] = (w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16]).rotate_left(1);
        }
        let (mut a, mut b, mut c, mut d, mut e) = (h0, h1, h2, h3, h4);
        for (i, &word) in w.iter().enumerate() {
            let (f, k) = match i {
                0..=19 => ((b & c) | ((!b) & d), 0x5A827999u32),
                20..=39 => (b ^ c ^ d, 0x6ED9EBA1u32),
                40..=59 => ((b & c) | (b & d) | (c & d), 0x8F1BBCDCu32),
                _ => (b ^ c ^ d, 0xCA62C1D6u32),
            };
            let temp = a
                .rotate_left(5)
                .wrapping_add(f)
                .wrapping_add(e)
                .wrapping_add(k)
                .wrapping_add(word);
            e = d;
            d = c;
            c = b.rotate_left(30);
            b = a;
            a = temp;
        }
        h0 = h0.wrapping_add(a);
        h1 = h1.wrapping_add(b);
        h2 = h2.wrapping_add(c);
        h3 = h3.wrapping_add(d);
        h4 = h4.wrapping_add(e);
    }

    let mut out = [0u8; 20];
    out[0..4].copy_from_slice(&h0.to_be_bytes());
    out[4..8].copy_from_slice(&h1.to_be_bytes());
    out[8..12].copy_from_slice(&h2.to_be_bytes());
    out[12..16].copy_from_slice(&h3.to_be_bytes());
    out[16..20].copy_from_slice(&h4.to_be_bytes());
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;

    #[test]
    fn websocket_accept_matches_rfc6455_vector() {
        assert_eq!(
            websocket_accept_key("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
        );
    }

    #[test]
    fn onebot_ws_call_blocking_roundtrip_skips_unrelated_events() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            let (mut s, _) = listener.accept().unwrap();
            let mut r = StdBufReader::new(s.try_clone().unwrap());
            let mut ws_key = String::new();
            loop {
                let mut line = String::new();
                r.read_line(&mut line).unwrap();
                if line == "\r\n" || line == "\n" || line.is_empty() {
                    break;
                }
                if let Some((k, v)) = line.split_once(':') {
                    if k.trim().eq_ignore_ascii_case("sec-websocket-key") {
                        ws_key = v.trim().to_string();
                    }
                }
            }
            let accept = websocket_accept_key(&ws_key);
            let resp = format!(
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n"
            );
            s.write_all(resp.as_bytes()).unwrap();
            let (fin, op, raw_req) = read_ws_frame_sync(&mut r, 65536).unwrap();
            assert!(fin);
            assert_eq!(op, 0x1);
            let req: serde_json::Value = serde_json::from_slice(&raw_req).unwrap();
            let echo = req["echo"].as_str().unwrap().to_string();
            // First push an unrelated heartbeat event
            let hb = br#"{"post_type":"meta_event","meta_event_type":"heartbeat"}"#;
            s.write_all(&[0x81, hb.len() as u8]).unwrap();
            s.write_all(hb).unwrap();
            // Then send matching echo response
            let reply = serde_json::json!({
                "status": "ok",
                "retcode": 0,
                "data": {"user_id": 100000001i64, "nickname": "TestBot"},
                "echo": echo,
            })
            .to_string();
            let rb = reply.as_bytes();
            s.write_all(&[0x81, rb.len() as u8]).unwrap();
            s.write_all(rb).unwrap();
            s.flush().unwrap();
        });
        let val = onebot_ws_call_blocking(
            &format!("ws://127.0.0.1:{port}"),
            None,
            "get_login_info",
            &serde_json::json!({}),
            Duration::from_secs(3),
        )
        .unwrap();
        server.join().unwrap();
        assert_eq!(val["retcode"], 0);
        assert_eq!(val["data"]["nickname"], "TestBot");
    }

    #[test]
    fn onebot_ws_call_blocking_reassembles_fragmented_frames_and_preserves_query() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = std::thread::spawn(move || {
            let (mut s, _) = listener.accept().unwrap();
            let mut r = StdBufReader::new(s.try_clone().unwrap());
            let mut req_line = String::new();
            r.read_line(&mut req_line).unwrap();
            assert!(
                req_line.contains("/?access_token=qtok123 "),
                "query string must be preserved in WS upgrade, got: {req_line}"
            );
            let mut ws_key = String::new();
            loop {
                let mut line = String::new();
                r.read_line(&mut line).unwrap();
                if line == "\r\n" || line == "\n" || line.is_empty() {
                    break;
                }
                if let Some((k, v)) = line.split_once(':') {
                    if k.trim().eq_ignore_ascii_case("sec-websocket-key") {
                        ws_key = v.trim().to_string();
                    }
                }
            }
            let accept = websocket_accept_key(&ws_key);
            let resp = format!(
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n"
            );
            s.write_all(resp.as_bytes()).unwrap();
            let (_fin, op, raw_req) = read_ws_frame_sync(&mut r, 65536).unwrap();
            assert_eq!(op, 0x1);
            let req: serde_json::Value = serde_json::from_slice(&raw_req).unwrap();
            let echo = req["echo"].as_str().unwrap().to_string();
            let reply = serde_json::json!({
                "status": "ok",
                "retcode": 0,
                "data": {"groups": [1, 2, 3]},
                "echo": echo,
            })
            .to_string();
            let bytes = reply.as_bytes();
            let split1 = bytes.len() / 3;
            let split2 = (bytes.len() * 2) / 3;
            // Frame 1: FIN=0, opcode=0x1 (Text)
            s.write_all(&[0x01, split1 as u8]).unwrap();
            s.write_all(&bytes[..split1]).unwrap();
            // Interleaved Ping control frame (FIN=1, opcode=0x9)
            s.write_all(&[0x89, 2, b'h', b'i']).unwrap();
            // Frame 2: FIN=0, opcode=0x0 (Continuation)
            let p2 = &bytes[split1..split2];
            s.write_all(&[0x00, p2.len() as u8]).unwrap();
            s.write_all(p2).unwrap();
            // Frame 3: FIN=1, opcode=0x0 (Final continuation)
            let p3 = &bytes[split2..];
            s.write_all(&[0x80, p3.len() as u8]).unwrap();
            s.write_all(p3).unwrap();
            s.flush().unwrap();
            // Expect Pong response to interleaved Ping
            let (pfin, pop, pdata) = read_ws_frame_sync(&mut r, 1024).unwrap();
            assert!(pfin && pop == 0xA && pdata == b"hi");
        });
        let val = onebot_ws_call_blocking(
            &format!("ws://127.0.0.1:{port}/?access_token=qtok123"),
            None,
            "get_group_list",
            &serde_json::json!({}),
            Duration::from_secs(3),
        )
        .unwrap();
        server.join().unwrap();
        assert_eq!(val["retcode"], 0);
        assert_eq!(val["data"]["groups"].as_array().unwrap().len(), 3);
    }

    #[tokio::test]
    async fn http_client_rejects_crlf_and_https_and_decodes_chunked() {
        let err_https = http_get_text("https://127.0.0.1:443/x", None, Duration::from_secs(1))
            .await
            .unwrap_err();
        assert_eq!(err_https.kind(), io::ErrorKind::Unsupported);

        let err_crlf = http_get_text(
            "http://127.0.0.1:80/ok",
            Some("tok\r\nX-Injected: 1"),
            Duration::from_secs(1),
        )
        .await
        .unwrap_err();
        assert_eq!(err_crlf.kind(), io::ErrorKind::InvalidInput);

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = std::thread::spawn(move || {
            if let Ok((mut s, _)) = listener.accept() {
                let mut buf = [0u8; 512];
                let _ = s.read(&mut buf);
                let _ = s.write_all(
                    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n7\r\n{\"ok\":t\r\n4\r\nrue}\r\n0\r\n\r\n",
                );
            }
        });
        let (status, body) = http_get_text(
            &format!("http://127.0.0.1:{port}/chunked"),
            None,
            Duration::from_secs(2),
        )
        .await
        .unwrap();
        let _ = handle.join();
        assert_eq!(status, 200);
        assert_eq!(body, "{\"ok\":true}");
    }
}
