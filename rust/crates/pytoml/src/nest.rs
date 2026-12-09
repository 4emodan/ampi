//! `class NestedDict` of `_parser.py`: finding or creating the table a key points into.

use crate::value::{Table, Value};

/// How `NestedDict` fails.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum NestError {
    /// `KeyError`: there is no nest behind the key, or an object other than a list is behind the last key.
    Key,
    /// `IndexError`: `cont[-1]` of an empty list (cannot happen after the `FROZEN` checks; kept as Python has it).
    Index,
}

/// `NestedDict.get_or_create_nest(key, access_lists=...)` on the table `dict`.
pub(crate) fn get_or_create_nest<'a>(
    dict: &'a mut Table,
    key: &[String],
    access_lists: bool,
) -> Result<&'a mut Table, NestError> {
    let mut cont: &'a mut Table = dict;
    for k in key {
        if !cont.contains_key(k) {
            cont.insert(k, Value::Table(Table::new()));
        }
        let Some(mut next) = cont.get_mut(k) else {
            return Err(NestError::Key);
        };
        if access_lists && let Value::Array(items) = next {
            next = items.last_mut().ok_or(NestError::Index)?;
        }
        match next {
            Value::Table(t) => cont = t,
            _ => return Err(NestError::Key),
        }
    }
    Ok(cont)
}

/// `NestedDict.append_nest_to_list(key)`.
pub(crate) fn append_nest_to_list(dict: &mut Table, key: &[String]) -> Result<(), NestError> {
    let Some((last_key, parents)) = key.split_last() else {
        return Err(NestError::Index);
    };
    let cont = get_or_create_nest(dict, parents, true)?;
    match cont.get_mut(last_key) {
        Some(Value::Array(list)) => list.push(Value::Table(Table::new())),
        Some(_) => return Err(NestError::Key),
        None => cont.insert(last_key, Value::Array(vec![Value::Table(Table::new())])),
    }
    Ok(())
}
