//! Values in `_parser.py`: `parse_value`, `parse_array`, `parse_inline_table`.
//!
//! In Python these three call each other for every level of nesting. Here they are one loop with a stack of the
//! open arrays and inline tables, so that the Rust stack does not depend on the document: the Python frames the
//! recursion would use are counted in [`Parser`]'s depth instead (a `parse_value` frame, a `parse_array` frame
//! and so on, in the order Python enters and leaves them), and `RecursionError` comes from that count.

use crate::datetime::{match_datetime, match_localtime};
use crate::error::Res;
use crate::flags::{FROZEN, Flags};
use crate::nest::{NestError, get_or_create_nest};
use crate::numbers::{match_number, parse_float, parse_int, special_float};
use crate::parser::{Parser, is_ws};
use crate::pyrepr::{repr_key, repr_str};
use crate::value::{Table, Value};

/// An array or inline table that is being read.
enum Open {
    /// `parse_array`: the items so far.
    Array(Vec<Value>),
    /// `parse_inline_table`: its `nested_dict` and `flags`, and the key of the pair whose value is being read.
    Inline {
        nested: Table,
        flags: Flags,
        key: Vec<String>,
    },
}

/// What a value starts with.
enum Start {
    /// A complete value and the position after it.
    Leaf(usize, Value),
    /// `[`
    Array,
    /// `{`
    Inline,
}

impl Parser {
    /// `parse_value(src, pos, parse_float)`: the position after the value and the value.
    pub(crate) fn parse_value(&mut self, pos: usize) -> Res<(usize, Value)> {
        self.touch()?;
        let base = self.depth();
        self.set_depth(base + 1); // the frame of parse_value
        let result = self.value_machine(pos);
        self.set_depth(base);
        result
    }

    /// The body of `parse_value` up to the first `[` or `{`.
    fn value_start(&mut self, pos: usize) -> Res<Start> {
        let c = self.at(pos);

        // Basic strings
        if c == Some('"') {
            let (end, s) = if self.starts_with("\"\"\"", pos) {
                self.parse_multiline_str(pos, false)?
            } else {
                self.parse_one_line_basic_str(pos)?
            };
            return Ok(Start::Leaf(end, Value::Str(s)));
        }
        // Literal strings
        if c == Some('\'') {
            let (end, s) = if self.starts_with("'''", pos) {
                self.parse_multiline_str(pos, true)?
            } else {
                self.parse_literal_str(pos)?
            };
            return Ok(Start::Leaf(end, Value::Str(s)));
        }
        // Booleans
        if c == Some('t') && self.starts_with("true", pos) {
            return Ok(Start::Leaf(pos + 4, Value::Bool(true)));
        }
        if c == Some('f') && self.starts_with("false", pos) {
            return Ok(Start::Leaf(pos + 5, Value::Bool(false)));
        }
        // Arrays
        if c == Some('[') {
            return Ok(Start::Array);
        }
        // Inline tables
        if c == Some('{') {
            return Ok(Start::Inline);
        }

        // Dates and times
        if let Some(m) = match_datetime(&self.src, pos) {
            self.touch()?; // match_to_datetime
            return match m.to_datetime() {
                Some(d) => Ok(Start::Leaf(m.end, Value::Datetime(d))),
                None => Err(self.err(pos, "Invalid date or datetime")),
            };
        }
        if let Some((d, end)) = match_localtime(&self.src, pos) {
            self.touch()?; // match_to_localtime
            return Ok(Start::Leaf(end, Value::Datetime(d)));
        }

        // Integers and "normal" floats. The regex will greedily match any type starting with a decimal char, so
        // it is located after the handling of dates and times.
        if let Some(m) = match_number(&self.src, pos) {
            self.touch()?; // match_to_number
            let text = self.slice(pos, m.end);
            let value = if m.float {
                Value::Float(parse_float(&text))
            } else {
                Value::Int(parse_int(&text)?)
            };
            return Ok(Start::Leaf(m.end, value));
        }

        // Special floats
        let first_three = self.slice(pos, pos + 3);
        if first_three == "inf" || first_three == "nan" {
            return Ok(Start::Leaf(
                pos + 3,
                Value::Float(special_float(&first_three)),
            ));
        }
        let first_four = self.slice(pos, pos + 4);
        if matches!(first_four.as_str(), "-inf" | "+inf" | "-nan" | "+nan") {
            return Ok(Start::Leaf(
                pos + 4,
                Value::Float(special_float(&first_four)),
            ));
        }

        Err(self.err(pos, "Invalid value"))
    }

    /// The part of `parse_key_value_pair` before the value: the key, `=` and the whitespace after it. Returns the
    /// position of the value and the key.
    pub(crate) fn pair_head(&mut self, pos: usize) -> Res<(usize, Vec<String>)> {
        let (pos, key) = self.parse_key(pos)?;
        if self.at(pos) != Some('=') {
            return Err(self.err(pos, "Expected '=' after a key in a key/value pair"));
        }
        let pos = self.skip_chars(pos + 1, is_ws)?;
        Ok((pos, key))
    }

    /// Enters `parse_key_value_pair` and the `parse_value` of its value (two frames) for an inline table: the
    /// position of the value and the key.
    fn enter_pair(&mut self, pos: usize) -> Res<(usize, Vec<String>)> {
        self.touch()?;
        self.add_depth(1); // parse_key_value_pair
        let (pos, key) = self.pair_head(pos)?;
        self.touch()?;
        self.add_depth(1); // parse_value
        Ok((pos, key))
    }

    /// The value at `pos` (inside the `parse_value` frame that [`Parser::parse_value`] entered), with `parse_array`
    /// and `parse_inline_table` run by the stack `open`.
    fn value_machine(&mut self, pos: usize) -> Res<(usize, Value)> {
        let mut open: Vec<Open> = Vec::new();
        let mut pos = pos;
        'value: loop {
            // At the start of a value, inside its parse_value frame.
            let (mut end, mut value) = match self.value_start(pos)? {
                Start::Leaf(end, value) => (end, value),
                Start::Array => {
                    self.touch()?;
                    self.add_depth(1); // parse_array
                    let p = self.skip_comments_and_array_ws(pos + 1)?;
                    if self.starts_with("]", p) {
                        self.sub_depth(1);
                        (p + 1, Value::Array(Vec::new()))
                    } else {
                        open.push(Open::Array(Vec::new()));
                        self.touch()?;
                        self.add_depth(1); // parse_value of the first item
                        pos = p;
                        continue 'value;
                    }
                }
                Start::Inline => {
                    self.touch()?;
                    self.add_depth(1); // parse_inline_table
                    self.touch()?; // NestedDict() and Flags()
                    let p = self.skip_chars(pos + 1, is_ws)?;
                    if self.starts_with("}", p) {
                        self.sub_depth(1);
                        (p + 1, Value::Table(Table::new()))
                    } else {
                        let (value_pos, key) = self.enter_pair(p)?;
                        open.push(Open::Inline {
                            nested: Table::new(),
                            flags: Flags::new(),
                            key,
                        });
                        pos = value_pos;
                        continue 'value;
                    }
                }
            };
            // The value is complete: its parse_value frame ends, and so, in turn, do the arrays and inline tables
            // it was the last item of.
            self.sub_depth(1);
            loop {
                let Some(top) = open.last_mut() else {
                    return Ok((end, value));
                };
                match top {
                    Open::Array(items) => {
                        items.push(value);
                        end = self.skip_comments_and_array_ws(end)?;
                        let c = self.at(end);
                        if c == Some(']') {
                            end += 1;
                        } else if c != Some(',') {
                            return Err(self.err(end, "Unclosed array"));
                        } else {
                            end = self.skip_comments_and_array_ws(end + 1)?;
                            if self.starts_with("]", end) {
                                end += 1;
                            } else {
                                // the next item
                                self.touch()?;
                                self.add_depth(1); // parse_value
                                pos = end;
                                continue 'value;
                            }
                        }
                        value = Value::Array(std::mem::take(items));
                        open.pop();
                        self.sub_depth(2); // parse_array, and the parse_value that called it
                    }
                    Open::Inline { nested, flags, key } => {
                        self.sub_depth(1); // parse_key_value_pair
                        let Some((key_stem, key_parent)) = key.split_last() else {
                            return Err(self.err(end, "Invalid initial character for a key part"));
                        };
                        self.touch()?; // Flags.is_
                        if flags.is_(key, FROZEN) {
                            return Err(self.err(
                                end,
                                &format!("Cannot mutate immutable namespace {}", repr_key(key)),
                            ));
                        }
                        self.touch()?; // NestedDict.get_or_create_nest
                        let nest = match get_or_create_nest(nested, key_parent, false) {
                            Ok(nest) => nest,
                            Err(NestError::Key | NestError::Index) => {
                                return Err(self.err(end, "Cannot overwrite a value"));
                            }
                        };
                        if nest.contains_key(key_stem) {
                            return Err(self.err(
                                end,
                                &format!("Duplicate inline table key {}", repr_str(key_stem)),
                            ));
                        }
                        let container = matches!(value, Value::Table(_) | Value::Array(_));
                        nest.insert(key_stem, value);
                        end = self.skip_chars(end, is_ws)?;
                        let c = self.at(end);
                        if c == Some('}') {
                            value = Value::Table(std::mem::take(nested));
                            open.pop();
                            self.sub_depth(2); // parse_inline_table, and the parse_value that called it
                            end += 1;
                            continue;
                        }
                        if c != Some(',') {
                            return Err(self.err(end, "Unclosed inline table"));
                        }
                        if container {
                            flags.set(key, FROZEN, true); // (a frame at the depth of get_or_create_nest)
                        }
                        let next = self.skip_chars(end + 1, is_ws)?;
                        let (value_pos, next_key) = self.enter_pair(next)?;
                        *key = next_key;
                        pos = value_pos;
                        continue 'value;
                    }
                }
            }
        }
    }
}
