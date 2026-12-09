//! `class Flags` of `_parser.py`: which keys are frozen (inline tables and arrays) or explicitly declared.
//!
//! The nested dicts of Python are a tree of [`Node`]s. Python's `_pending_flags` set of `(key, flag)` pairs, which
//! stores every prefix of a dotted key as a tuple of its own, is kept as one entry per key-value line (the whole
//! path and the range of prefix lengths); applying it sets the same flags.

use std::collections::HashMap;

/// `Flags.FROZEN`: an immutable namespace (inline array or inline table).
pub(crate) const FROZEN: u8 = 0b01;
/// `Flags.EXPLICIT_NEST`: a nest that has been explicitly created and can no longer be opened with `[table]`.
pub(crate) const EXPLICIT_NEST: u8 = 0b10;

/// `{"flags": set, "recursive_flags": set, "nested": dict}`.
#[derive(Default)]
struct Node {
    flags: u8,
    recursive_flags: u8,
    nested: HashMap<String, Node>,
}

impl Drop for Node {
    /// Frees a deep tree without recursion.
    fn drop(&mut self) {
        let mut pending: Vec<Node> = self.nested.drain().map(|e| e.1).collect();
        while let Some(mut n) = pending.pop() {
            pending.extend(n.nested.drain().map(|e| e.1));
        }
    }
}

/// `add_pending(cont_key, EXPLICIT_NEST)` for the prefixes `path[..n]` of one line, `from <= n <= to`.
struct Pending {
    path: Vec<String>,
    from: usize,
    to: usize,
}

/// `Flags`.
#[derive(Default)]
pub(crate) struct Flags {
    root: Node,
    pending: Vec<Pending>,
}

impl Flags {
    pub(crate) fn new() -> Self {
        Self::default()
    }

    /// `Flags.add_pending(path[..n], EXPLICIT_NEST)` for every `n` in `from..=to`.
    pub(crate) fn add_pending_prefixes(&mut self, path: Vec<String>, from: usize, to: usize) {
        self.pending.push(Pending { path, from, to });
    }

    /// `Flags.finalize_pending`.
    pub(crate) fn finalize_pending(&mut self) {
        let pending = std::mem::take(&mut self.pending);
        for p in pending {
            let mut cont = &mut self.root;
            for (i, k) in p.path.iter().enumerate().take(p.to) {
                cont = cont.nested.entry(k.clone()).or_default();
                if i + 1 >= p.from {
                    cont.flags |= EXPLICIT_NEST;
                }
            }
        }
    }

    /// Whether the pending flags would be applied (for the order of the calls Python makes).
    pub(crate) fn has_pending(&self) -> bool {
        !self.pending.is_empty()
    }

    /// `Flags.unset_all(key)`.
    pub(crate) fn unset_all(&mut self, key: &[String]) {
        let Some((stem, parents)) = key.split_last() else {
            return;
        };
        let mut cont = &mut self.root.nested;
        for k in parents {
            match cont.get_mut(k) {
                Some(node) => cont = &mut node.nested,
                None => return,
            }
        }
        cont.remove(stem);
    }

    /// `Flags.set(key, flag, recursive=...)`.
    pub(crate) fn set(&mut self, key: &[String], flag: u8, recursive: bool) {
        let mut cont = &mut self.root;
        for k in key {
            cont = cont.nested.entry(k.clone()).or_default();
        }
        if !key.is_empty() {
            if recursive {
                cont.recursive_flags |= flag;
            } else {
                cont.flags |= flag;
            }
        }
    }

    /// `Flags.is_(key, flag)`.
    pub(crate) fn is_(&self, key: &[String], flag: u8) -> bool {
        let Some((stem, parents)) = key.split_last() else {
            return false; // document root has no flags
        };
        let mut cont = &self.root.nested;
        for k in parents {
            let Some(inner) = cont.get(k) else {
                return false;
            };
            if inner.recursive_flags & flag != 0 {
                return true;
            }
            cont = &inner.nested;
        }
        cont.get(stem)
            .is_some_and(|n| (n.flags | n.recursive_flags) & flag != 0)
    }

    /// The first `n` in `from..=to` for which `Flags.is_(path[..n], EXPLICIT_NEST)` holds (`EXPLICIT_NEST` is never
    /// recursive, so that is the flag of the node of the prefix itself).
    pub(crate) fn first_explicit_prefix(
        &self,
        path: &[String],
        from: usize,
        to: usize,
    ) -> Option<usize> {
        let mut cont = &self.root.nested;
        for (i, k) in path.iter().enumerate().take(to) {
            let node = cont.get(k)?;
            if i + 1 >= from && node.flags & EXPLICIT_NEST != 0 {
                return Some(i + 1);
            }
            cont = &node.nested;
        }
        None
    }
}
