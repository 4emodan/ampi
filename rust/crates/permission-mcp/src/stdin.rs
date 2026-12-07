//! Lines of stdin as Python's `for line in sys.stdin` delivers them (text mode, universal newlines): a line ends
//! at `\n`, `\r` or `\r\n`; a `\r` at the very end of what has been read waits for the next byte (it may be the
//! first half of `\r\n`) until EOF; the last line may have no terminator.

/// Accumulates bytes and hands out complete lines (terminator removed).
#[derive(Debug, Default)]
pub struct LineSplitter {
    buf: Vec<u8>,
    /// Where the next scan for a terminator starts (everything before it has none).
    scan: usize,
}

impl LineSplitter {
    /// Adds bytes and returns the lines they complete.
    pub fn feed(&mut self, data: &[u8]) -> Vec<Vec<u8>> {
        self.buf.extend_from_slice(data);
        self.lines(false)
    }

    /// EOF: the lines still held (a final `\r`, then a last line without a terminator).
    pub fn finish(&mut self) -> Vec<Vec<u8>> {
        let mut lines = self.lines(true);
        if !self.buf.is_empty() {
            lines.push(std::mem::take(&mut self.buf));
        }
        self.scan = 0;
        lines
    }

    fn lines(&mut self, eof: bool) -> Vec<Vec<u8>> {
        let mut out = Vec::new();
        let mut start = 0;
        let mut i = self.scan.max(start);
        while i < self.buf.len() {
            match self.buf[i] {
                b'\n' => {
                    out.push(self.buf[start..i].to_vec());
                    start = i + 1;
                    i = start;
                }
                b'\r' => {
                    let next = self.buf.get(i + 1).copied();
                    if next.is_none() && !eof {
                        break; // (maybe the first half of \r\n)
                    }
                    out.push(self.buf[start..i].to_vec());
                    start = if next == Some(b'\n') { i + 2 } else { i + 1 };
                    i = start;
                }
                _ => i += 1,
            }
        }
        self.buf.drain(..start);
        self.scan = i - start;
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn lines(parts: &[&[u8]]) -> Vec<String> {
        let mut s = LineSplitter::default();
        let mut out = Vec::new();
        for p in parts {
            out.extend(s.feed(p));
        }
        out.extend(s.finish());
        out.into_iter()
            .map(|l| String::from_utf8_lossy(&l).into_owned())
            .collect()
    }

    #[test]
    fn newlines_of_all_kinds() {
        assert_eq!(lines(&[b"a\nb\r\nc\rd"]), ["a", "b", "c", "d"]);
        assert_eq!(lines(&[b"a\n\nb"]), ["a", "", "b"]);
        assert_eq!(lines(&[b""]), Vec::<String>::new());
        assert_eq!(lines(&[b"a\n"]), ["a"]);
        assert_eq!(lines(&[b"a\r"]), ["a"]);
    }

    #[test]
    fn pieces_and_a_held_cr() {
        assert_eq!(
            lines(&[b"{\"id\": 3, \"meth", b"od\": 1}\n"]),
            ["{\"id\": 3, \"method\": 1}"]
        );
        assert_eq!(lines(&[b"a\r", b"\nb\n"]), ["a", "b"]);
        let mut s = LineSplitter::default();
        assert!(s.feed(b"a\r").is_empty());
        assert_eq!(s.feed(b"b\n"), vec![b"a".to_vec(), b"b".to_vec()]);
    }
}
