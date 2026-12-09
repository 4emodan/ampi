//! Python's float text: `repr(float)` (= `str(float)`) and `format(float, "g")` (the `:g` of an f-string).

/// Shortest round-trip digits and the decimal exponent of a finite, non-zero `x`: `x = 0.d1d2d3... * 10**decpt`.
///
/// Rust's `{:e}` finds the shortest digit string that round-trips, but when two strings of that length both
/// do and the value lies exactly between them it takes the upper one, where Python (David Gay's `dtoa`, mode 0)
/// takes the even one (`2056655888558458.25` is `...458.2` in Python). So the correctly rounded string of that
/// length (exact value, ties to even) is used when it round-trips, which it does whenever one of that length can.
fn shortest_digits(x: f64) -> (String, i32) {
    let ax = x.abs();
    let shortest = split_exp(&format!("{ax:e}"));
    let n = shortest.0.len();
    let exact = split_exp(&format!("{ax:.prec$e}", prec = n.saturating_sub(1)));
    let round_trips = format!("{}e{}", exact.0, exact.1 - i32::try_from(n).unwrap_or(0))
        .parse::<f64>()
        .is_ok_and(|back| back == ax);
    if exact.0.len() == n && round_trips {
        exact
    } else {
        shortest
    }
}
fn split_exp(text: &str) -> (String, i32) {
    let (mant, exp) = text.split_once('e').unwrap_or((text, "0"));
    let digits: String = mant.chars().filter(char::is_ascii_digit).collect();
    let exp: i32 = exp.parse().unwrap_or(0);
    (digits, exp + 1)
}

fn push_exponent(out: &mut String, exp10: i32) {
    out.push('e');
    out.push(if exp10 < 0 { '-' } else { '+' });
    out.push_str(&format!("{:02}", exp10.abs()));
}

/// `repr(x)` / `str(x)` of a Python float: `1.0`, `0.1`, `1e+16`, `1e-05`, `-0.0`, `inf`, `-inf`, `nan`.
///
/// Scientific notation when the decimal exponent is below -4 or above 16, at least two exponent digits, `.0`
/// added to a whole number (`float_repr_style == "short"`, `PyOS_double_to_string(x, 'r', 0, Py_DTSF_ADD_DOT_0)`).
#[must_use]
pub fn repr(x: f64) -> String {
    if x.is_nan() {
        return "nan".to_owned();
    }
    if x.is_infinite() {
        return if x < 0.0 { "-inf" } else { "inf" }.to_owned();
    }
    let sign = if x.is_sign_negative() { "-" } else { "" };
    if x == 0.0 {
        return format!("{sign}0.0");
    }
    let (digits, decpt) = shortest_digits(x);
    let n = i32::try_from(digits.len()).unwrap_or(i32::MAX);
    let mut out = String::from(sign);
    if decpt > 16 || decpt <= -4 {
        // d[.ddd]e+XX
        out.push_str(&digits[..1]);
        if digits.len() > 1 {
            out.push('.');
            out.push_str(&digits[1..]);
        }
        push_exponent(&mut out, decpt - 1);
    } else if decpt <= 0 {
        out.push_str("0.");
        out.push_str(&"0".repeat(usize::try_from(-decpt).unwrap_or(0)));
        out.push_str(&digits);
    } else if decpt >= n {
        out.push_str(&digits);
        out.push_str(&"0".repeat(usize::try_from(decpt - n).unwrap_or(0)));
        out.push_str(".0");
    } else {
        let split = usize::try_from(decpt).unwrap_or(0);
        out.push_str(&digits[..split]);
        out.push('.');
        out.push_str(&digits[split..]);
    }
    out
}

/// `format(x, "g")`: six significant digits, trailing zeros removed, scientific below `1e-4` and from `1e6`.
///
/// `1e15` is `1e+15`, `100000.0` is `100000`, `0.1 + 0.2` is `0.3`, `-0.0` is `-0`, `5e-324` is
/// `4.94066e-324`, `nan` and `inf` as in `repr`. Correctly rounded from the exact binary value, ties to even.
#[must_use]
pub fn format_g(x: f64) -> String {
    if x.is_nan() {
        return "nan".to_owned();
    }
    if x.is_infinite() {
        return if x < 0.0 { "-inf" } else { "inf" }.to_owned();
    }
    let sign = if x.is_sign_negative() { "-" } else { "" };
    if x == 0.0 {
        return format!("{sign}0");
    }
    // five digits after the point in scientific notation: six significant digits, rounded exactly
    let text = format!("{:.5e}", x.abs());
    let (digits, decpt) = split_exp(&text);
    let exp10 = decpt - 1;
    let trimmed = digits.trim_end_matches('0');
    let trimmed = if trimmed.is_empty() { "0" } else { trimmed };
    let mut out = String::from(sign);
    if !(-4..6).contains(&exp10) {
        out.push_str(&trimmed[..1]);
        if trimmed.len() > 1 {
            out.push('.');
            out.push_str(&trimmed[1..]);
        }
        push_exponent(&mut out, exp10);
    } else if exp10 >= 0 {
        let int_len = usize::try_from(exp10 + 1).unwrap_or(1);
        if trimmed.len() <= int_len {
            out.push_str(trimmed);
            out.push_str(&"0".repeat(int_len - trimmed.len()));
        } else {
            out.push_str(&trimmed[..int_len]);
            out.push('.');
            out.push_str(&trimmed[int_len..]);
        }
    } else {
        out.push_str("0.");
        out.push_str(&"0".repeat(usize::try_from(-exp10 - 1).unwrap_or(0)));
        out.push_str(trimmed);
    }
    out
}
