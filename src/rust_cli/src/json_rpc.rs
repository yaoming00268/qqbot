//! `serde_json`-backed JSON helpers and local loopback TCP JSON-line RPC client.

use serde_json::Value;
use std::io::{BufRead, BufReader, Write};
use std::net::{SocketAddr, TcpStream};
use std::time::Duration;

pub(crate) enum RpcOutcome {
    Ok(String),
    ConnectFailed,
    InterruptedAfterSend,
}

pub(crate) fn parse_json_object(raw: &str) -> Option<Value> {
    match serde_json::from_str::<Value>(raw).ok()? {
        v @ Value::Object(_) => Some(v),
        _ => None,
    }
}

/// Top-level string lookup using `serde_json` (ignores nested shadowed keys).
pub(crate) fn json_get_str(json: &str, key: &str) -> Option<String> {
    parse_json_object(json)?
        .get(key)?
        .as_str()
        .map(str::to_owned)
}

/// Top-level integer lookup using `serde_json`.
pub(crate) fn json_get_i64(json: &str, key: &str) -> Option<i64> {
    parse_json_object(json)?.get(key)?.as_i64()
}

/// Strict top-level boolean lookup (rejects `"truefoo"`, `"falsebar"`, strings, numbers).
pub(crate) fn json_get_bool(json: &str, key: &str) -> Option<bool> {
    parse_json_object(json)?.get(key)?.as_bool()
}

pub(crate) fn tcp_json_line_ex(port: u16, payload: &str, read_timeout_secs: u64) -> RpcOutcome {
    let addr: SocketAddr = ([127, 0, 0, 1], port).into();
    let mut stream = match TcpStream::connect_timeout(&addr, Duration::from_secs(2)) {
        Ok(s) => s,
        Err(_) => return RpcOutcome::ConnectFailed,
    };
    let _ = stream.set_read_timeout(Some(Duration::from_secs(read_timeout_secs)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(5)));
    if stream.write_all(payload.as_bytes()).is_err()
        || stream.write_all(b"\n").is_err()
        || stream.flush().is_err()
    {
        return RpcOutcome::InterruptedAfterSend;
    }
    let mut reader = BufReader::new(stream);
    let mut line = String::new();
    match reader.read_line(&mut line) {
        Ok(n) if n > 0 => RpcOutcome::Ok(line.trim_end_matches(['\r', '\n']).to_string()),
        _ => RpcOutcome::InterruptedAfterSend,
    }
}

pub(crate) fn tcp_json_line(port: u16, payload: &str) -> Option<String> {
    match tcp_json_line_ex(port, payload, 30) {
        RpcOutcome::Ok(s) => Some(s),
        _ => None,
    }
}
