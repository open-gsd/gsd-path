use std::io::Read;

use serde_json::Value;

const MAX_RESPONSE_MIB: u64 = 64;
const MAX_RESPONSE_BYTES: u64 = MAX_RESPONSE_MIB * 1024 * 1024;

pub fn read_json(response: ureq::Response) -> Result<Value, String> {
    let too_large =
        || format!("The monitor response is too large to load (limit: {MAX_RESPONSE_MIB} MiB).");
    if response
        .header("Content-Length")
        .and_then(|value| value.parse::<u64>().ok())
        .is_some_and(|len| len > MAX_RESPONSE_BYTES)
    {
        return Err(too_large());
    }

    // Read one byte past the limit to distinguish an exact fit from a cut-off body.
    let mut body = Vec::new();
    response
        .into_reader()
        .take(MAX_RESPONSE_BYTES + 1)
        .read_to_end(&mut body)
        .map_err(|err| format!("Could not read the complete monitor response: {err}"))?;
    if body.len() as u64 > MAX_RESPONSE_BYTES {
        return Err(too_large());
    }
    serde_json::from_slice(&body).map_err(|err| format!("The monitor returned invalid JSON: {err}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{BufRead, BufReader, Write};
    use std::net::{TcpListener, TcpStream};
    use std::thread;
    use std::time::Duration;

    fn read_http_response(
        headers: &str,
        send_body: impl FnOnce(TcpStream) + Send + 'static,
    ) -> Result<Value, String> {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let headers = headers.to_owned();
        let server = thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            stream
                .set_read_timeout(Some(Duration::from_secs(10)))
                .unwrap();
            stream
                .set_write_timeout(Some(Duration::from_secs(10)))
                .unwrap();
            let mut request = BufReader::new(stream);
            let mut line = String::new();
            loop {
                line.clear();
                assert_ne!(request.read_line(&mut line).unwrap(), 0);
                if line == "\r\n" {
                    break;
                }
            }
            let mut stream = request.into_inner();
            write!(
                stream,
                "HTTP/1.1 200 OK\r\nConnection: close\r\n{headers}\r\n"
            )
            .unwrap();
            send_body(stream);
        });
        let response = ureq::AgentBuilder::new()
            .timeout(Duration::from_secs(20))
            .build()
            .get(&format!("http://{addr}"))
            .call()
            .unwrap();
        let result = read_json(response);
        server.join().unwrap();
        result
    }

    #[test]
    fn reads_an_eleven_mib_response() {
        let len = 11 * 1024 * 1024;
        let result =
            read_http_response(&format!("Content-Length: {len}\r\n"), move |mut stream| {
                write!(stream, "\"{}\"", "x".repeat(len - 2)).unwrap();
            });
        assert_eq!(result.unwrap().as_str().unwrap().len(), len - 2);
    }

    #[test]
    fn rejects_a_truncated_response_even_when_the_prefix_is_valid_json() {
        let result = read_http_response("Content-Length: 30\r\n", |mut stream| {
            stream.write_all(b"{}").unwrap();
        });
        assert!(result.unwrap_err().contains("complete monitor response"));
    }

    #[test]
    fn rejects_an_oversized_response_with_a_declared_length() {
        let len = MAX_RESPONSE_BYTES + 1;
        let result = read_http_response(&format!("Content-Length: {len}\r\n"), |_| {});
        assert!(result.unwrap_err().contains("too large to load"));
    }

    #[test]
    fn rejects_an_oversized_response_without_a_declared_length() {
        let result = read_http_response("", |mut stream| {
            let block = [b' '; 64 * 1024];
            for _ in 0..MAX_RESPONSE_BYTES / block.len() as u64 {
                stream.write_all(&block).unwrap();
            }
            stream.write_all(b" ").unwrap();
        });
        assert!(result.unwrap_err().contains("too large to load"));
    }
}
