//! Lines of stdin as Python's `for line in sys.stdin` delivers them on Linux (`newline="\n"`): a line ends at `\n`
//! and nowhere else (a `\r` stays in the line; `str.strip()` removes a trailing one later). The last line may have
//! no terminator.

/// Accumulates bytes and hands out complete lines (terminator removed).
#[derive(Debug, Default)]
pub struct LineSplitter {
    buf: Vec<u8>,
    /// Where the next scan for a `\n` starts (everything before it has none).
    scan: usize,
}

impl LineSplitter {
    /// Adds bytes and returns the lines they complete.
    pub fn feed(&mut self, data: &[u8]) -> Vec<Vec<u8>> {
        self.buf.extend_from_slice(data);
        let mut out = Vec::new();
        let mut start = 0;
        while let Some(off) = self.buf[self.scan.max(start)..]
            .iter()
            .position(|&b| b == b'\n')
        {
            let end = self.scan.max(start) + off;
            out.push(self.buf[start..end].to_vec());
            start = end + 1;
        }
        self.scan = self.buf.len().max(start);
        self.buf.drain(..start);
        self.scan -= start;
        out
    }

    /// EOF: the last line, if it has no terminator.
    pub fn finish(&mut self) -> Vec<Vec<u8>> {
        self.scan = 0;
        if self.buf.is_empty() {
            Vec::new()
        } else {
            vec![std::mem::take(&mut self.buf)]
        }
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
    fn only_newline_ends_a_line() {
        assert_eq!(lines(&[b"a\nb\r\nc\rd"]), ["a", "b\r", "c\rd"]);
        assert_eq!(lines(&[b"a\n\nb"]), ["a", "", "b"]);
        assert_eq!(lines(&[b""]), Vec::<String>::new());
        assert_eq!(lines(&[b"a\n"]), ["a"]);
        assert_eq!(lines(&[b"a\r"]), ["a\r"]);
        assert_eq!(lines(&[b"a\r\n"]), ["a\r"]);
    }

    #[test]
    fn pieces() {
        assert_eq!(
            lines(&[b"{\"id\": 3, \"meth", b"od\": 1}\n"]),
            ["{\"id\": 3, \"method\": 1}"]
        );
        assert_eq!(lines(&[b"a\r", b"\nb\n"]), ["a\r", "b"]);
        let mut s = LineSplitter::default();
        assert!(s.feed(b"abc").is_empty());
        assert!(s.feed(b"def").is_empty());
        assert_eq!(s.feed(b"\nx\ny"), vec![b"abcdef".to_vec(), b"x".to_vec()]);
        assert_eq!(s.finish(), vec![b"y".to_vec()]);
    }
}
