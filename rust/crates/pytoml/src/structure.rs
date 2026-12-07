//! The structure of a document in `_parser.py`: `loads`, `create_dict_rule`, `create_list_rule`,
//! `key_value_rule`, `parse_key_value_pair`, `parse_key`, `parse_key_part`.

use crate::error::{LoadError, Res};
use crate::flags::{EXPLICIT_NEST, FROZEN};
use crate::nest::{NestError, append_nest_to_list, get_or_create_nest};
use crate::parser::{Parser, is_bare_key, is_ws};
use crate::pyrepr::repr_key;
use crate::value::Value;

/// `char in KEY_INITIAL_CHARS`.
fn is_key_initial(c: char) -> bool {
    is_bare_key(c) || c == '"' || c == '\''
}

fn index_error() -> LoadError {
    LoadError::Python {
        error_type: "IndexError",
        message: "list index out of range".to_owned(),
    }
}

impl Parser {
    /// The statements of `loads`, up to the end of the document.
    pub(crate) fn parse_document(&mut self) -> Res<()> {
        self.frame(|p| {
            p.touch()?; // NestedDict(), Flags(), Output(...) and make_safe_parse_float
            let mut pos = 0;
            let mut header: Vec<String> = Vec::new();
            loop {
                // 1. Skip line leading whitespace
                pos = p.skip_chars(pos, is_ws)?;
                // 2. Parse rules: end of file, end of line, comment, key/value pair, append dict to list (and
                //    move to its namespace), create dict (and move to its namespace)
                let Some(c) = p.at(pos) else { break };
                if c == '\n' {
                    pos += 1;
                    continue;
                }
                if is_key_initial(c) {
                    pos = p.key_value_rule(pos, &header)?;
                    pos = p.skip_chars(pos, is_ws)?;
                } else if c == '[' {
                    let second = p.at(pos + 1);
                    p.finalize_pending()?;
                    (pos, header) = if second == Some('[') {
                        p.create_list_rule(pos)?
                    } else {
                        p.create_dict_rule(pos)?
                    };
                    pos = p.skip_chars(pos, is_ws)?;
                } else if c != '#' {
                    return Err(p.err(pos, "Invalid statement"));
                }
                // 3. Skip comment
                pos = p.skip_comment(pos)?;
                // 4. Expect end of line or end of file
                let Some(c) = p.at(pos) else { break };
                if c != '\n' {
                    return Err(p.err(pos, "Expected newline or end of document after a statement"));
                }
                pos += 1;
            }
            Ok(())
        })
    }

    /// `Flags.finalize_pending` (and the `set` calls it makes).
    fn finalize_pending(&mut self) -> Res<()> {
        self.frame(|p| {
            if p.flags.has_pending() {
                p.touch()?;
            }
            p.flags.finalize_pending();
            Ok(())
        })
    }

    /// `create_dict_rule(src, pos, out)`: the position after `]` and the header key.
    fn create_dict_rule(&mut self, pos: usize) -> Res<(usize, Vec<String>)> {
        self.frame(|p| {
            let pos = p.skip_chars(pos + 1, is_ws)?; // skip "["
            let (pos, key) = p.parse_key(pos)?;
            p.touch()?; // Flags.is_
            if p.flags.is_(&key, EXPLICIT_NEST) || p.flags.is_(&key, FROZEN) {
                return Err(p.err(pos, &format!("Cannot declare {} twice", repr_key(&key))));
            }
            p.touch()?; // Flags.set
            p.flags.set(&key, EXPLICIT_NEST, false);
            p.touch()?; // NestedDict.get_or_create_nest
            match get_or_create_nest(&mut p.root, &key, true) {
                Ok(_) => {}
                Err(NestError::Key) => return Err(p.err(pos, "Cannot overwrite a value")),
                Err(NestError::Index) => return Err(index_error()),
            }
            if !p.starts_with("]", pos) {
                return Err(p.err(pos, "Expected ']' at the end of a table declaration"));
            }
            Ok((pos + 1, key))
        })
    }

    /// `create_list_rule(src, pos, out)`: the position after `]]` and the header key.
    fn create_list_rule(&mut self, pos: usize) -> Res<(usize, Vec<String>)> {
        self.frame(|p| {
            let pos = p.skip_chars(pos + 2, is_ws)?; // skip "[["
            let (pos, key) = p.parse_key(pos)?;
            p.touch()?; // Flags.is_
            if p.flags.is_(&key, FROZEN) {
                return Err(p.err(
                    pos,
                    &format!("Cannot mutate immutable namespace {}", repr_key(&key)),
                ));
            }
            // Free the namespace now that it points to another empty list item...
            p.touch()?; // Flags.unset_all
            p.flags.unset_all(&key);
            // ...but this key precisely is still prohibited from table declaration
            p.touch()?; // Flags.set
            p.flags.set(&key, EXPLICIT_NEST, false);
            // NestedDict.append_nest_to_list, which calls get_or_create_nest
            p.frame(|p| p.touch())?;
            match append_nest_to_list(&mut p.root, &key) {
                Ok(()) => {}
                Err(NestError::Key) => return Err(p.err(pos, "Cannot overwrite a value")),
                Err(NestError::Index) => return Err(index_error()),
            }
            if !p.starts_with("]]", pos) {
                return Err(p.err(pos, "Expected ']]' at the end of an array declaration"));
            }
            Ok((pos + 2, key))
        })
    }

    /// `key_value_rule(src, pos, out, header, parse_float)`: the position after the value.
    fn key_value_rule(&mut self, pos: usize, header: &[String]) -> Res<usize> {
        self.frame(|p| {
            let (pos, key, value) = p.parse_key_value_pair(pos)?;
            let Some((key_stem, key_parent)) = key.split_last() else {
                return Err(index_error());
            };
            let mut abs_key_parent: Vec<String> = header.to_vec();
            abs_key_parent.extend_from_slice(key_parent);

            // relative_path_cont_keys: header + key[:i] for i in range(1, len(key)); running the generator is
            // a frame of its own, and so is each call it feeds (`is_`, `add_pending`)
            p.touch()?;
            if key.len() > 1 {
                p.touch()?;
                let mut path = header.to_vec();
                path.extend_from_slice(&key[..key.len() - 1]);
                let (from, to) = (header.len() + 1, header.len() + key.len() - 1);
                // Check that dotted key syntax does not redefine an existing table
                if let Some(n) = p.flags.first_explicit_prefix(&path, from, to) {
                    return Err(p.err(
                        pos,
                        &format!(
                            "Cannot redefine namespace {}",
                            repr_key(path.get(..n).unwrap_or(&[]))
                        ),
                    ));
                }
                // Containers in the relative path can't be opened with the table syntax or dotted key/value
                // syntax in following table sections.
                p.flags.add_pending_prefixes(path, from, to);
            }

            p.touch()?; // Flags.is_
            if p.flags.is_(&abs_key_parent, FROZEN) {
                return Err(p.err(
                    pos,
                    &format!(
                        "Cannot mutate immutable namespace {}",
                        repr_key(&abs_key_parent)
                    ),
                ));
            }

            p.touch()?; // NestedDict.get_or_create_nest
            let nest = match get_or_create_nest(&mut p.root, &abs_key_parent, true) {
                Ok(nest) => nest,
                Err(NestError::Key) => return Err(p.err(pos, "Cannot overwrite a value")),
                Err(NestError::Index) => return Err(index_error()),
            };
            if nest.contains_key(key_stem) {
                return Err(p.err(pos, "Cannot overwrite a value"));
            }
            // Mark inline table and array namespaces recursively immutable
            if matches!(value, Value::Table(_) | Value::Array(_)) {
                // (Flags.set is a frame at the depth of get_or_create_nest, which passed)
                let mut full = header.to_vec();
                full.extend(key.iter().cloned());
                p.flags.set(&full, FROZEN, true);
            }
            nest.insert(key_stem, value);
            Ok(pos)
        })
    }

    /// `parse_key_value_pair(src, pos, parse_float)`: the position after the value, the key and the value.
    pub(crate) fn parse_key_value_pair(&mut self, pos: usize) -> Res<(usize, Vec<String>, Value)> {
        self.frame(|p| {
            let (pos, key) = p.pair_head(pos)?;
            let (pos, value) = p.parse_value(pos)?;
            Ok((pos, key, value))
        })
    }

    /// `parse_key(src, pos)`: the position after the key and its parts.
    pub(crate) fn parse_key(&mut self, pos: usize) -> Res<(usize, Vec<String>)> {
        self.frame(|p| {
            let (pos, part) = p.parse_key_part(pos)?;
            let mut key = vec![part];
            let mut pos = p.skip_chars(pos, is_ws)?;
            loop {
                if p.at(pos) != Some('.') {
                    return Ok((pos, key));
                }
                pos = p.skip_chars(pos + 1, is_ws)?;
                let (next, part) = p.parse_key_part(pos)?;
                key.push(part);
                pos = p.skip_chars(next, is_ws)?;
            }
        })
    }

    /// `parse_key_part(src, pos)`.
    fn parse_key_part(&mut self, pos: usize) -> Res<(usize, String)> {
        self.frame(|p| match p.at(pos) {
            Some(c) if is_bare_key(c) => {
                let end = p.skip_chars(pos, is_bare_key)?;
                Ok((end, p.slice(pos, end)))
            }
            Some('\'') => p.parse_literal_str(pos),
            Some('"') => p.parse_one_line_basic_str(pos),
            _ => Err(p.err(pos, "Invalid initial character for a key part")),
        })
    }
}
