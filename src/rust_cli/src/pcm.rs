//! Zero-dependency native PCM16 (24 kHz mono) WAV validator and crossfade joiner.
//! Invoked by Python voice pipeline (`voice_pcm.py` / `voice_synthesis.py`) to eliminate
//! per-chunk Python sample loops and external ffmpeg subprocess overhead.

use std::fs::{self, File};
use std::io::{BufWriter, Read, Write};
use std::path::Path;

const TARGET_SAMPLE_RATE: u32 = 24_000;
const TARGET_CHANNELS: u16 = 1;
const TARGET_BITS_PER_SAMPLE: u16 = 16;
const MIN_JOINED_FRAMES: usize = 2_400;

struct WavData {
    sample_rate: u32,
    channels: u16,
    bits_per_sample: u16,
    audio_format: u16,
    samples: Vec<i16>,
}

fn read_u16_le(bytes: &[u8], off: usize) -> Result<u16, String> {
    if off + 2 > bytes.len() {
        return Err("unexpected EOF reading u16".into());
    }
    Ok(u16::from_le_bytes([bytes[off], bytes[off + 1]]))
}

fn read_u32_le(bytes: &[u8], off: usize) -> Result<u32, String> {
    if off + 4 > bytes.len() {
        return Err("unexpected EOF reading u32".into());
    }
    Ok(u32::from_le_bytes([
        bytes[off],
        bytes[off + 1],
        bytes[off + 2],
        bytes[off + 3],
    ]))
}

fn parse_wav_pcm16(path: &Path) -> Result<WavData, String> {
    let mut file = File::open(path).map_err(|e| format!("open {}: {}", path.display(), e))?;
    let mut buf = Vec::new();
    file.read_to_end(&mut buf)
        .map_err(|e| format!("read {}: {}", path.display(), e))?;
    if buf.len() < 44 || &buf[0..4] != b"RIFF" || &buf[8..12] != b"WAVE" {
        return Err("invalid RIFF/WAVE header".into());
    }
    let mut pos = 12usize;
    let mut audio_format = 0u16;
    let mut channels = 0u16;
    let mut sample_rate = 0u32;
    let mut bits_per_sample = 0u16;
    let mut found_fmt = false;
    let mut data_slice: Option<&[u8]> = None;

    while pos + 8 <= buf.len() {
        let chunk_id = &buf[pos..pos + 4];
        let chunk_size = read_u32_le(&buf, pos + 4)? as usize;
        pos += 8;
        if pos + chunk_size > buf.len() {
            return Err("truncated WAV chunk".into());
        }
        if chunk_id == b"fmt " {
            if chunk_size < 16 {
                return Err("fmt chunk too short".into());
            }
            audio_format = read_u16_le(&buf, pos)?;
            channels = read_u16_le(&buf, pos + 2)?;
            sample_rate = read_u32_le(&buf, pos + 4)?;
            bits_per_sample = read_u16_le(&buf, pos + 14)?;
            found_fmt = true;
        } else if chunk_id == b"data" {
            data_slice = Some(&buf[pos..pos + chunk_size]);
        }
        pos += chunk_size + (chunk_size & 1);
    }

    if !found_fmt {
        return Err("missing fmt chunk".into());
    }
    let raw = data_slice.ok_or_else(|| "missing data chunk".to_string())?;
    if raw.len() % 2 != 0 {
        return Err("incomplete PCM16 sample in data chunk".into());
    }
    let mut samples = Vec::with_capacity(raw.len() / 2);
    for pair in raw.as_chunks::<2>().0 {
        samples.push(i16::from_le_bytes([pair[0], pair[1]]));
    }
    Ok(WavData {
        sample_rate,
        channels,
        bits_per_sample,
        audio_format,
        samples,
    })
}

fn write_wav_pcm16_24k(path: &Path, samples: &[i16]) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("mkdir {}: {}", parent.display(), e))?;
    }
    let data_bytes = u32::try_from(samples.len())
        .ok()
        .and_then(|n| n.checked_mul(2))
        .ok_or_else(|| "audio size overflow".to_string())?;
    let riff_size = 36u32
        .checked_add(data_bytes)
        .ok_or_else(|| "RIFF size overflow".to_string())?;
    let byte_rate: u32 = TARGET_SAMPLE_RATE * (TARGET_CHANNELS as u32) * 2;
    let block_align: u16 = TARGET_CHANNELS * 2;

    let file = File::create(path).map_err(|e| format!("create {}: {}", path.display(), e))?;
    let mut w = BufWriter::with_capacity(64 * 1024, file);
    w.write_all(b"RIFF").map_err(|e| e.to_string())?;
    w.write_all(&riff_size.to_le_bytes())
        .map_err(|e| e.to_string())?;
    w.write_all(b"WAVE").map_err(|e| e.to_string())?;
    w.write_all(b"fmt ").map_err(|e| e.to_string())?;
    w.write_all(&16u32.to_le_bytes())
        .map_err(|e| e.to_string())?;
    w.write_all(&1u16.to_le_bytes())
        .map_err(|e| e.to_string())?;
    w.write_all(&TARGET_CHANNELS.to_le_bytes())
        .map_err(|e| e.to_string())?;
    w.write_all(&TARGET_SAMPLE_RATE.to_le_bytes())
        .map_err(|e| e.to_string())?;
    w.write_all(&byte_rate.to_le_bytes())
        .map_err(|e| e.to_string())?;
    w.write_all(&block_align.to_le_bytes())
        .map_err(|e| e.to_string())?;
    w.write_all(&TARGET_BITS_PER_SAMPLE.to_le_bytes())
        .map_err(|e| e.to_string())?;
    w.write_all(b"data").map_err(|e| e.to_string())?;
    w.write_all(&data_bytes.to_le_bytes())
        .map_err(|e| e.to_string())?;
    for &s in samples {
        w.write_all(&s.to_le_bytes()).map_err(|e| e.to_string())?;
    }
    w.flush().map_err(|e| e.to_string())
}

fn is_ready_24k_mono(wav: &WavData) -> bool {
    wav.audio_format == 1
        && wav.channels == TARGET_CHANNELS
        && wav.bits_per_sample == TARGET_BITS_PER_SAMPLE
        && wav.sample_rate == TARGET_SAMPLE_RATE
}

pub fn run_pcm_validate(args: &[String]) -> i32 {
    if args.len() < 2 {
        eprintln!("usage: qqbot_cli pcm-validate <source.wav> <target.wav> [--max-seconds N] [--max-mb N]");
        return 2;
    }
    let src = Path::new(&args[0]);
    let dst = Path::new(&args[1]);
    let mut max_seconds: f64 = 120.0;
    let mut max_mb: f64 = 20.0;
    let mut i = 2usize;
    while i < args.len() {
        if args[i] == "--max-seconds" && i + 1 < args.len() {
            max_seconds = args[i + 1].parse().unwrap_or(max_seconds);
            i += 2;
        } else if args[i] == "--max-mb" && i + 1 < args.len() {
            max_mb = args[i + 1].parse().unwrap_or(max_mb);
            i += 2;
        } else {
            i += 1;
        }
    }
    let wav = match parse_wav_pcm16(src) {
        Ok(w) => w,
        Err(_) => return 3,
    };
    if !is_ready_24k_mono(&wav) {
        return 3;
    }
    let frames = wav.samples.len();
    let duration = frames as f64 / TARGET_SAMPLE_RATE as f64;
    let bytes = (frames * 2) as f64;
    if frames == 0 || duration > max_seconds || bytes > max_mb * 1024.0 * 1024.0 {
        eprintln!("PCM audio empty or exceeds limits");
        return 4;
    }
    if let Err(err) = fs::copy(src, dst) {
        eprintln!("copy failed: {}", err);
        return 1;
    }
    println!(
        "{{\"ok\":true,\"frames\":{},\"duration\":{:.6}}}",
        frames, duration
    );
    0
}

pub fn run_pcm_join(args: &[String]) -> i32 {
    let mut output: Option<String> = None;
    let mut crossfade_ms: usize = 0;
    let mut max_seconds: f64 = 120.0;
    let mut chunks: Vec<(String, usize, usize)> = Vec::new();
    let mut i = 0usize;
    while i < args.len() {
        match args[i].as_str() {
            "--output" if i + 1 < args.len() => {
                output = Some(args[i + 1].clone());
                i += 2;
            }
            "--crossfade-ms" if i + 1 < args.len() => {
                crossfade_ms = args[i + 1].parse().unwrap_or(0);
                i += 2;
            }
            "--max-seconds" if i + 1 < args.len() => {
                max_seconds = args[i + 1].parse().unwrap_or(max_seconds);
                i += 2;
            }
            "--chunk" if i + 1 < args.len() => {
                let spec = &args[i + 1];
                if let Some((meta_str, path_str)) = spec.split_once('|') {
                    let (pause, trans) = if let Some((p, t)) = meta_str.split_once(':') {
                        (
                            p.parse::<usize>().unwrap_or(0),
                            t.parse::<usize>().unwrap_or(0),
                        )
                    } else {
                        (meta_str.parse::<usize>().unwrap_or(0), 0)
                    };
                    chunks.push((path_str.to_string(), pause, trans));
                } else {
                    chunks.push((spec.clone(), 0, 0));
                }
                i += 2;
            }
            _ => i += 1,
        }
    }
    let out_path = match output {
        Some(p) if !chunks.is_empty() => Path::new(&p).to_path_buf(),
        _ => {
            eprintln!("usage: qqbot_cli pcm-join --output <out.wav> [--crossfade-ms N] [--max-seconds N] --chunk <pause_ms>|<path> ...");
            return 2;
        }
    };

    let mut joined: Vec<i16> = Vec::new();
    for (idx, (chunk_path, pause_ms, trans_ms)) in chunks.iter().enumerate() {
        let wav = match parse_wav_pcm16(Path::new(chunk_path)) {
            Ok(w) => w,
            Err(err) => {
                eprintln!("{}", err);
                return 3;
            }
        };
        if !is_ready_24k_mono(&wav) {
            eprintln!("chunk must be 24kHz mono PCM16");
            return 3;
        }
        if wav.samples.is_empty() {
            eprintln!("chunk is empty");
            return 4;
        }
        if idx > 0 && *pause_ms > 0 {
            let pad = (TARGET_SAMPLE_RATE as usize).saturating_mul(*pause_ms) / 1000;
            if ((joined.len().saturating_add(pad)) as f64) / (TARGET_SAMPLE_RATE as f64)
                > max_seconds
            {
                eprintln!("joined audio exceeds max_duration_seconds");
                return 4;
            }
            joined.resize(joined.len() + pad, 0i16);
            joined.extend_from_slice(&wav.samples);
        } else if !joined.is_empty() && (crossfade_ms > 0 || *trans_ms > 0) {
            let eff_cf = crossfade_ms.max(*trans_ms);
            let target_cf = (TARGET_SAMPLE_RATE as usize) * eff_cf / 1000;
            let count = target_cf.min(joined.len()).min(wav.samples.len());
            let base = joined.len() - count;
            for offset in 0..count {
                let phase = std::f64::consts::PI * (offset as f64 + 1.0) / (count as f64 + 1.0);
                let alpha = 0.5 * (1.0 - phase.cos());
                let prev = joined[base + offset] as f64;
                let curr = wav.samples[offset] as f64;
                let mixed = (prev * (1.0 - alpha) + curr * alpha).round();
                joined[base + offset] = mixed.clamp(i16::MIN as f64, i16::MAX as f64) as i16;
            }
            joined.extend_from_slice(&wav.samples[count..]);
        } else {
            joined.extend_from_slice(&wav.samples);
        }
        if (joined.len() as f64) / (TARGET_SAMPLE_RATE as f64) > max_seconds {
            eprintln!("joined audio exceeds max_duration_seconds");
            return 4;
        }
    }
    if joined.len() < MIN_JOINED_FRAMES {
        eprintln!("joined audio too short");
        return 4;
    }
    if let Err(err) = write_wav_pcm16_24k(&out_path, &joined) {
        eprintln!("{}", err);
        return 1;
    }
    let duration = joined.len() as f64 / TARGET_SAMPLE_RATE as f64;
    println!(
        "{{\"ok\":true,\"frames\":{},\"duration\":{:.6}}}",
        joined.len(),
        duration
    );
    0
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::env;
    use std::process;

    #[test]
    fn roundtrip_and_crossfade_join() {
        let dir = env::temp_dir().join(format!("qqbot_pcm_test_{}", process::id()));
        let _ = fs::create_dir_all(&dir);
        let c1 = dir.join("c1.wav");
        let c2 = dir.join("c2.wav");
        let out = dir.join("voice.wav");
        write_wav_pcm16_24k(&c1, &vec![1000i16; 2400]).expect("write c1");
        write_wav_pcm16_24k(&c2, &vec![-1000i16; 2400]).expect("write c2");

        let code = run_pcm_join(&[
            "--output".into(),
            out.to_string_lossy().to_string(),
            "--crossfade-ms".into(),
            "10".into(),
            "--max-seconds".into(),
            "30".into(),
            "--chunk".into(),
            format!("0|{}", c1.display()),
            "--chunk".into(),
            format!("0|{}", c2.display()),
        ]);
        assert_eq!(code, 0);
        let merged = parse_wav_pcm16(&out).expect("parse merged");
        assert_eq!(merged.samples.len(), 4800 - 240);
        let _ = fs::remove_dir_all(&dir);
    }
}
