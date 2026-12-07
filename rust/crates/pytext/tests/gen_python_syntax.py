# Regenerates tests/common/python_syntax.rs: for each (pattern, flags), what Python 3.12.3's re.compile does (the
# exception type, message and position, or the group count and names) and, for a pattern it accepts, the result of
# search and fullmatch on a few texts (span of every group). The patterns are written by hand (every construct of
# the grammar that matters, every error of the parser and compiler) and generated: a grammar of valid patterns,
# and mutations of them (a character deleted, inserted or replaced) that mostly make errors.
#
# Standalone, so run it outside the worktree:
#   cd /tmp && ~/.local/bin/uv run --no-project --python 3.12.3 python <worktree>/rust/crates/pytext/tests/gen_python_syntax.py out.rs
# then copy out.rs over tests/common/python_syntax.rs and run cargo fmt. With --json PATH COUNT SEED it writes COUNT
# generated cases as JSON lines instead (for the ignored test in tests/regex_syntax_fuzz.rs).
import json
import random
import re
import sys
import warnings

if sys.version_info[:3] != (3, 12, 3):
    sys.exit(f"must run on Python 3.12.3 (this is {sys.version.split()[0]})")

warnings.simplefilter("ignore")
BS = chr(92)  # a backslash, written this way so no tool turns the escapes below into characters
I, M, S, X, A, U = re.I, re.M, re.S, re.X, re.A, re.U


def bs(p):
    """In the hand-written patterns `@` stands for a backslash."""
    return p.replace("@", BS)


def outcome(pattern, flags, texts):
    try:
        rx = re.compile(pattern, flags)
    except re.error as e:
        return {"err": "error", "msg": e.msg, "pos": e.pos}
    except (OverflowError, ValueError, IndexError) as e:
        return {"err": type(e).__name__, "msg": str(e), "pos": None}
    runs = []
    for t in texts:
        row = [t]
        for fn in (rx.search, rx.fullmatch):
            m = fn(t)
            if m is None:
                row.append(None)
            else:
                row.append([None if m.span(i) == (-1, -1) else list(m.span(i)) for i in range(rx.groups + 1)])
        runs.append(row)
    return {"groups": rx.groups, "names": sorted(rx.groupindex.items(), key=lambda kv: kv[1]), "runs": runs}


TEXTS = ["", "a", "b", "ab", "ba", "aab", "abab", "a b", "A", "B", "aB", "Ab", "1", "a1_", "\n", "a\n", "é",
         "É", "K", "k", "K", "ſ", "s", "S", "ac", "abc", "bc", "c", "aa", "bb", "x", " ", "a\nb"]


def hand_texts(pattern):
    """The texts for a hand-written pattern: a core set, then the ones built from its own literal characters."""
    rnd = random.Random(pattern)
    lits = [c for c in pattern if c.isalnum() or c in " \n_"]
    extra = []
    if lits:
        for _ in range(4):
            extra.append("".join(rnd.choice(lits) for _ in range(rnd.randint(1, 5))))
        extra.append("".join(lits[:6]))
    base = ["", "a", "b", "ab", "aab", "abc", "A", "AB", "a b", "\n", "a\n", "é", "K", "k", "K", "1", "_",
            "ba", "aa", "x"]
    base = rnd.sample(base, 5)
    return list(dict.fromkeys(base + extra[:4] + extra[-1:]))


HAND = []


def h(pattern, flags=0):
    HAND.append((bs(pattern), flags))


# ---- verbose
for p in [
    "(?x) a b c", "(?x)a b # comment@n c", "(?x) a@ b", "(?x)[ a]b", "(?x)a{ 2}", "(?x)a # c", "(?x)@#a", "(?x)a#)@nb",
    "(?x)[#]", "(?x)[ ]", "(?x)[@ ]", "(?x)(a) @1", "(?x)a   *", "(?x)(?# c) a", "(?x)a{2} {3}", "(?x)@ ", "(?x)a|b c",
    "(?x)(a|b) c", "(?x)a#@@nb", "(?x)a #@@@nb", "(?x:a b)", "a(?x: b c)d", "a(?x: b c)d", "(?-x:a b)", "(?x)(?-x: a b)",
    "(?x)(?-x:a b) c", "(?x)(?i) a", "(?x) (?i) a", "(?i)(?x) a b", "a|(?x) b", "a(?x)", "(?x)a #@@", "(?x)a #",
    "(?x)a@t b", "(?x)a" + "@x20" + "b", "(?x)a@n b", "(?x)(?P<n> a ) (?P=n)", "(?x)(?P<n a>b)", "(?x)( ?:a)",
    "(?x)(? :a)", "(?x)a{1, 2}", "(?x)a{1,2 }", "(?x)a ? b", "(?x)a + b", "(?x)a*  ?b", "(?x)a ??", "(?x) * a",
    "(?x)(?= a b)", "(?x)(?<= a b)c", "(?x)(?>a b)", "(?x)a (?(1)b|c)", "(?x)(a)(?(1) b | c )", "(?x)[a - z]",
    "(?x)[a@- z]", "(?x)#@@nabc", "(?x) a", "(?x)a b", "(?x)@u0020a", "(?x)a #" + "@N{DIGIT ONE}",
    "(?x)a|#x@nb", "(?x)a|b #c@n|d", "(?x)a@", "(?x)#@", "(?x)[a #@]b", "(?x)a (?# x ) b", "(?x)a(?#", "(?#)a",
]:
    h(p)
    h(p, X)
    if "@n" in p:
        h(p.replace("@n", chr(10)))
        h(p.replace("@n", chr(10)), X)
h("a b", X)
h("a b # c", X)
h("a b # c", X | I)
h("(?-x)a", X)
h("(?-x:a b)", X)
h("(?x:a b) c", X)
h("a|b c", X)
h("(?x)a|b c", X)
h("(a b) # x", X)
h("[a b]", X)
h("@ a", X)
h("a{2, 3}", X)
h("a{ 2,3}", X)

# ---- scoped flags
for p in [
    "(?i:a)b", "(?i:a)B", "(?-i:a)b", "(?-i:a)B", "(?s:.)", "(?-s:.)", "(?m:^a$)", "(?-m:^a$)", "(?ia:x)", "(?i:(?-i:a))",
    "(?i:(?-i:a)b)", "(?i:a(?-i:b))", "(?im-s:^a.$)", "(?s-i:A.)", "(?i-s:A.)", "(?u:@w)", "(?a:@w)", "(?ai:k)",
    "(?a:@w+)", "(?i:[a-z])", "(?i:@w)", "(?i:a)*", "(?i:a){2}", "((?i:a)|b)", "(?i:a|b)c", "(?=(?i:a))a", "(?<=(?i:a))b",
    "(a)(?i:@1)", "(?i:(a))@1", "(?i:a)(?-i:a)", "(?i:)", "(?i:)*", "x(?i:)y", "(?s:a.b)", "(?s:(?-s:.))", "(?m:^)",
    "(?m:$)", "(?m:(?-m:$))", "(?m:a$)b", "a(?m:^b)", "(?i:a)+?", "(?i:a)++", "(?i:a)*+", "(?>(?i:a))", "(?i:(?>a))",
    "(?i-i:a)", "(?ii:a)", "(?imsxa:a)", "(?-imsx:a)", "(?imsx-imsx:a)", "(?i:@u212a)", "(?i:@u017f)", "(?ia:@u017f)",
    "(?i:s)", "(?ai:s)", "(?a:(?u:@w))", "(?u:(?a:@w))", "(?a)(?u:@w)", "(?s:.)(?-s:.)", "(?i:a)(?i:b)", "(?i)(?-i:a)",
    "(?i)(?-i:a)A", "(?i:a)|b", "(?i:a)|B", "a|(?i:b)", "a|(?i:B)", "(?:(?i:a)b)*", "(?i:(?:a)b)", "(?-i:(?i:a))",
    "(?i:[^a])", "(?i:[^a]b)", "(?-i:[^a])", "(?i:@bk@b)", "(?a:@bk@b)", "(?a:@B)", "(?i:x)(?-i:x)(?i:x)",
    "(?s:.*)", "(?s:.+?)c", "(?m:^|a)", "(?i:[@u212a])", "(?i:(?-i:[a-z]))", "(?x:a b)", "(?x: a | b )c", "(?-x:a b)",
    "(?i:a(?:b(?-i:c)))", "(?:(?i:a)|(?-i:b))+", "(?i:a)?", "(?i:a){0}", "(?i:a){,2}", "(?i:a){1,2}?", "(?i:(?P<n>a))",
    "(?i:(?P<n>a))(?P=n)", "(?s:(?P<n>.))", "(?i:x*)", "(?i:@d)", "(?a:@d)", "(?a:@s)", "(?u:@s)", "(?a:[@s])",
]:
    h(p)
    h(p, I)
    h(p, I | S | M)
for p in ["(?i:a)b", "(?-i:a)b", "(?-s:.)", "(?-m:^a$)", "(?u:@w)", "(?a:@w)", "(?i:@w)", "(?a:(?u:@w))"]:
    h(p, A)
    h(p, A | I)
    h(p, S)
    h(p, M)

# ---- ASCII mode
for p in [
    "(?a)@w+", "(?a)@d", "(?a)@s", "(?a)@b", "(?a)@B", "(?a)[@w]", "(?a)[^@w]", "(?a)@W", "(?a)@D", "(?a)@S", "(?ai)k", "(?ai)s",
    "(?ai)[k]", "(?ai)[a-z]", "(?ai)[^k]", "(?ai)@u212a", "(?ai)@u017f", "(?ai)[@u212a]", "(?a)(?i)k", "(?ai)@u00e9",
    "(?ai)@u00c9", "(?i)@u00e9", "(?ai)@w@W", "(?a)[@u0430-@u044f]", "(?a)[@d-@s]x", "(?a)x{2}", "(?a)@bx@b", "(?a)@Bx",
    "(?ai)@u0130", "(?ai)i", "(?ai)@u0131", "(?a)[a-z@d]+", "(?ai)[A-Z]+", "(?ai)[a-z]+", "(?ai)(a)@1", "(?ai)[@U00010400]",
    "(?ai)[@U00010428-@U00010430]", "(?ai)[@u0200-@U00010400]", "(?a)(?x) a b", "(?ax) a b", "(?ia)ss", "(?ia)@u00df",
    "(?a)^@s*$", "(?a)@s+", "(?a)[@s]+", "(?a)[^@s]+", "(?a)[^@S]+", "(?a)[^@D]+", "(?a)@w+@b", "(?a)@b@w+", "(?a)(?<=@w)x",
    "(?a)(?<!@w)x", "(?a)(?=@w)x", "(?a)(?i:K)", "(?a)(?i:@u212a)", "(?a)(?u:@w)", "(?a)(?u:(?i:k))", "(?a)(?-i:k)",
]:
    h(p)
    h(p, I)
for p in ["@w+", "@d+", "@s+", "@b", "@B", "k", "[k]", "[^@w]", "@W+", "[a-z]+", "[@w]", "@S+", "@D", "x@bx"]:
    h(p, A)
    h(p, A | I)
h("@w", A | U)
h("(?a)", U)
h("(?u)", A)
h("(?a)(?u)")
h("(?u)(?a)")
h("(?au)")
h("(?ua)")
h("(?aL)")
h("(?Lu)")
h("(?au:a)")
h("(?a-u:a)")
h("(?-a:a)")
h("(?-u:a)")
h("(?-L:a)")
h("(?L)a")
h("(?L:a)")
h("a", re.L)
h("a(", re.L)
h("a", A | re.L)
h("(?a)a", re.L)
h("a", U)
h("a", 512)
h("a", 1024)
h("(?a:a)", U)

# ---- atomic groups and possessive quantifiers
for p in [
    "(?>a+)a", "(?>a|ab)c", "(?>a|ab)b", "a*+a", "a++b", "a?+a", "a{1,2}+a", "(a)*+", "(?>(a)|b)+", "(?:a|ab)*+c", "(?>)", "(?>a*)*",
    "(?>a)*", "(?>a)+b", "(?>a+)+b", "(a+)+b", "(?>(a+))b", "(?>a|b)*c", "(?>(?:a|ab))c", "a*+", "a++", "a?+", "a{2}+", "a{2,}+",
    "a{,2}+", "a{0}+", "a*+*", "a*+?", "a*?+", "a*++", "a+++", "a?+?", "(?>a", "(?>", "(?>a)?+", "(?>a)*+", "(?>a){2}", "(?>a){2}+",
    "(?:a)*+", "(?:ab)*+b", "(?:ab)*+a", "(ab)*+b", "(?=a)*+", "[ab]*+b", "[ab]*+a", ".*+a", ".*+", ".++", "@w*+@d", "@w++@d",
    "a*+(?=b)", "(?>a*)(?=b)", "(a*+)b", "(?>a*+)", "(?>(a)|(b))+", "(?>(a)|(b))*+", "(?P<n>a)*+@w", "(?>a|ab)(?>c|cd)",
    "(?>(?>a))", "(?>(?>a|ab)c)", "(?>x(?=y))y", "(?>x(?!y))y", "(?<=a)(?>b)", "(?>(?<=a)b)", "(?>a)$", "(?>a$)", "^(?>a+)$",
    "(?>a+)$", "(?>a+$)", "a++$", "(?i)(?>a+)A", "(?>a+)(?i)", "(?>(a+)b|a)", "(?>(a))@1", "(?>a)(?P<x>b)(?P=x)", "(?>a|b|)c",
    "(?>|a)", "(?>a|)", "(?>a||b)", "x*+x", "x?+x", "(?:x*+)x", "(?>x*)x*", "(?x)a *+ b", "(?x) a + + b", "a+ +b", "a{1,3}+b",
    "(?:a{1,3}+)b", "(?:a*b)*+c", "(?:(a)|b)*+c", "(?:(a)|b)++c", "(?:(?:a|b)c)*+d", "(?>(?:a|ab)(?:c|bcd))d", "(a|ab)(c|bcd)(d*)",
]:
    h(p)
h("(?>a+)a", I)
h("a*+A", I)
h("a++b", S | M)

# ---- conditionals
for p in [
    "(a)?(?(1)b|c)", "(a)?(?(1)b)", "(?P<n>a)?(?(n)b|c)", "(a)(?(1)|b)", "(a)?(?(1)b|)", "(?(1)a|b)(c)", "(a)(?(2)b)", "(?(0)a)",
    "(?(1)a|b|c)", "(a)(?(1)a|b|c)", "(?(x)a)", "(?(@u00e9)a)", "(?P<@u00e9>a)?(?(@u00e9)b|c)", "(a)?(?(1)(?(1)b|c)|d)",
    "(?:(a)|b)(?(1)c|d)", "((a)|b)(?(2)c|d)", "(a)?(?(1)b|c){2}", "(a)?(?(1)(?=b)|c)", "(a)?b(?(1)c)", "(a(?(1)b|c))",
    "(?:(a)|(b))(?(2)x|y)", "(a)?(?(1)b|c)+", "(?:(a)?(?(1)b|c))+", "(a)?(?:(?(1)b|c)x)", "(?(1", "(?(", "(?()a)", "(?(1)a",
    "(?(1)a|b", "(a)(?(1)a|b", "(?(a b)x)", "(?(1)a|b)", "(?(1073741823)a)", "(?(1073741824)a)", "(?(01)a)(a)", "(a)(?(01)b)",
    "(a)(?(+1)b)", "(a)(?(1 )b)", "(a)(?( 1)b)", "(a)(?(@u0661)b)", "(a)?(?(1)b|c)d", "(a)?(?(1)|)", "(a)?(?(1))", "(a)?(?(1)|b)",
    "(a)?(?(1)b|c)$", "^(a)?(?(1)b|c)$", "(a)?(?(1)b|c)@1", "(?:(a)|b)@1", "(a)|b(?(1)c|d)", "(a)|(b)(?(1)c|d)",
    "(?P<n>a)|b(?(n)c|d)", "(a)?(?(1)(b)|(c))(?(2)x|y)", "(a)?(?(1)b|c)(?(1)d|e)", "(a)?(?(1)b|(?(1)c|d))", "(?<=(a))(?(1)b|c)",
    "(?<=(?(1)a|b))", "(a)(?<=(?(1)a|b))", "(?<=a(?(1)b|c))", "(a)?(?(1)(?<=a)b|c)", "(a)?(?(1)b|c)*", "(a)?(?(1)b|c)*?",
    "(a)?(?(1)b|c)*+", "(a)?(?(1)b|c){1,2}", "(?i)(a)?(?(1)B|C)", "(?i:(a)?(?(1)B|C))", "(?x)(a)? (?(1) b | c )", "(a)?(?x:(?(1) b | c ))",
    "(?>(a)?(?(1)b|c))", "(?>(a))(?(1)b|c)", "(a)*(?(1)b|c)", "(a)*?(?(1)b|c)", "(a)+(?(1)b|c)", "(?:(a)|x)*(?(1)b|c)", "(?:(a)|b)+(?(1)x|y)",
    "(?:(a)|b)*(?(1)x|y)", "(?:(a)b|ac)+(?(1)x|y)", "(?:(a)b|ac)(?(1)x|y)", "(?:a(b)|ac)(?(1)x|y)", "(?:a(b)|a)(?(1)x|y)",
    "(?=(a))?(?(1)b|c)", "(?=(a))(?(1)a|b)", "(?!(a))(?(1)a|b)", "(?!(a)b)(?(1)a|b)", "(?!(a)b)(?(1)a|c)", "(?=(a)|b)(?(1)a|b)",
]:
    h(p)
h("(a)?(?(1)B|C)", I)
h("(?P<n>a)?(?(n)b|c)", S | M)

# ---- group names
for p in [
    "(?P<@u00e9>a)(?P=@u00e9)", "(?P<_x1>a)", "(?P<a@u00b7b>x)", "(?P<1a>x)", "(?P<@uff41>x)", "(?P<@u212a>k)", "(?P<a b>x)",
    "(?P<x@u200d>a)", "(?P<@u0301a>a)", "(?P<@U00010000>a)", "(?P<@U0001d400>x)", "(?P<@u03b1@u03b2>a)(?P=@u03b1@u03b2)",
    "(?P<@u4e2d@u6587>a)", "(?P<a1>a)(?P<A1>b)", "(?P<@u00e9>a)(?P<e@u0301>b)", "(?P<@u00e9>a)(?P<@u00e9>b)", "(?P<n>a)(?P<n>b)",
    "(?P<@u00e9>a)(?P=@u00e9", "(?P=@u00e9)", "(?P<@u00e9", "(?P<@u00e9>", "(?P<>a)", "(?P<", "(?P=", "(?P=)", "(?P=n", "(?P<n", "(?P<n>",
    "(?P<n>(?P=n))", "(?P<n>a)(?P=n)", "(?P=n)(?P<n>a)", "(a(?P=m)", "(?P<n>a)(?P=m)", "(?P<__>a)", "(?P<_>a)", "(?P<a>a)(?P<b>b)(?P=b)(?P=a)",
    "(?P<n>a)|(?P<n>b)", "(?P<@u0660>a)", "(?P<a@u0660>a)", "(?P<a@u0301>a)", "(?P<@u2118>a)", "(?P<@u1885>a)", "(?P<@u00aa>a)",
    "(?P<a-b>a)", "(?P<a.b>a)", "(?P<a@nb>a)", "(?P<a" + "@x00" + "b>a)", "(?P<a@u200bb>a)", "(?P<a@u0085b>a)", "(?P<a@ud7ffb>a)",
    "(?P<a'b>a)", "(?P<a\"b>a)", "(?P<a'\"b>a)", "(?P<'>a)", "(?P<\">a)", "(?P<@@>a)", "(?P<a@@b>a)", "(?P<a@>b>a)", "(?P<n@>>a)",
    "(?P=n@)", "(?P<n>a)(?P=n@))", "(?P<@u00e9>a)(?(@u00e9)b|c)", "(?P<n>a)?(?(n)b|c)", "(?P<n>a)?(?(m)b|c)", "(?P<n>a)?(?(1)b|c)",
    "(?P<n>a)?(?(n b)b|c)", "(?P<>", "(?P>a)", "(?Px)", "(?P", "(?", "(", "(?P<@u00e9@u00e9>a)", "(?P<a@U0001d7ce>a)",
    "(?P<@U0001d7ce>a)", "(?P<@u0e01>a)", "(?P<@u0e31>a)", "(?P<@u0e01@u0e31>a)", "(?P<@u0300>a)", "(?P<a@u0300>a)",
]:
    h(p)

# ---- error messages and positions
for p in [
    "(?z)", "(?i", "(?i-", "(?i-)", "(?i-:a)", "(?-:a)", "(?-i", "(?-i)", "(?ix", "(?i:", "(?i-z:a)", "(?iz)", "(?i" + "@" + ")", "(?i@a)",
    "(?i-i)a", "(?i-i:a)", "(?x-x:a)", "(?t)a", "(?t:a)", "(?-t:a)", "(?it:a)", "(?i-t:a)", "(?i)a(?i)", "a(?i)", "(?i)(?s)a", "(?i)(?-s:a)",
    "(?i)@u00e9(?s)", "(?is)a", "(?i)(?i)a", "(?x)(?x)a", "(?i)b(?s)", "(a)(?i)", "(?:(?i))", "(?:(?i)a)", "(?=(?i))", "((?i))",
    "(?#", "(?#a", "(?#a)b", "(?#" + "@" + ")b)", "(?#a@", "(?#@", "(?#)", "(?#)*", "a(?#)*", "(?#)a*", "(?#))", "(?#()",
    "(?<", "(?<a)", "(?<=", "(?<=a", "(?<=a*)", "(?<=a*)(", "(?<=a|bc)", "(?<=a|b)", "(?<!a|bc)", "(?<=(a)|b)", "(?<=a{2})b", "(?<=a{1,2})b",
    "(?<=a?)b", "(?<=(?:a|b){2})c", "(?<=@w)b", "(?<=@w+)b", "(?<=[ab])c", "(?<=a$)", "(?<=^a)b", "(?<=@b)x", "(?<=(?<=a)b)c", "(?<=(?=a)b)",
    "(?<=(a)@1)b", "(?<=(a))@1", "(?<=a(b))@1", "(a)(?<=@1)", "(a)(?<=(?P=a))", "(?P<a>x)(?<=(?P=a))", "(?<=(?P<a>x)(?P=a))", "(?<=a{4294967294}a{4294967294})",
    "(?<=a{4294967294})", "(?<=a{4294967294}a)", "(?<=a{1,4294967294})", "(?<=(?:a{4294967294}){2})", "(?<=(?:a{65536}){65536})",
    "(?=", "(?=a", "(?!a", "(?:", "(?:a", "(", "()", "(a", ")", "a)", "(a))", "((a)", "(?:a))", "(?=a))", "[", "[a", "[a-", "[a-]", "[]", "[]a]", "[^]", "[^]a]",
    "[z-a]", "[a-a]", "[a-@d]", "[@d-a]", "[@d-@w]", "[a-@w]", "[@w-a]", "[a-@n]", "[@a-@b]", "[@b-a]", "[@x61-@x62]", "[@x61-@x]",
    "[@x]", "[@u12]", "[@U1234567]", "[@U00110000]", "[@q]", "[@8]", "[@9]", "[@1]", "[@12]", "[@123]", "[@377]", "[@400]", "[@0]", "[@00]", "[@000]",
    "[@0000]", "[@777]", "[a-z-9]", "[a-z-]", "[-a]", "[a-b-c]", "[@w-]", "[-@w]", "[@w-@w]", "[a--]", "[--a]", "[+--]", "[a-@]]", "[@]]", "[a@]]", "[[]",
    "[[a]", "[[:alpha:]]", "[a&&b]", "[a--b]", "[a~~b]", "[a||b]", "[@N{DIGIT ONE}]", "[@N{DIGIT ONE}-9]", "[0-@N{DIGIT NINE}]", "[@N{x}]",
    "*", "+", "?", "{", "{}", "{1}", "{1,2}", "{,}", "{,2}", "{1,}", "a{", "a{}", "a{1", "a{1,", "a{1,2", "a{,", "a{,}", "a{a}", "a{ 1}", "a{1 }", "a{1, 2}",
    "a{-1}", "a{+1}", "a{1}{2}", "a{1}*", "a**", "a*+*", "a+*", "a?*", "a*?*", "a{2}?{3}", "a{3,2}", "a{2,2}", "a{0}", "a{0,0}", "a{,0}", "a{65535}",
    "a{65536}", "a{4294967294}", "a{4294967295}", "a{4294967296}", "a{1,4294967295}", "a{4294967295,}", "a{4294967295,1}", "a{,4294967295}", "a{4294967294,4294967295}",
    "a{99999999999}", "a{1,99999999999}", "a{99999999999,1}", "a{" + "9" * 4300 + "}", "a{" + "9" * 4301 + "}", "a{1," + "9" * 4301 + "}", "a{" + "9" * 4301 + ",1}",
    "a{" + "0" * 4301 + "}", "a{" + "0" * 4300 + "1}", "a{4294967295," + "9" * 4301 + "}", "a{" + "1" + "0" * 4299 + "}", "(?:a{4294967295})",
    "a{3}b{4294967295}", "^*", "$*", "^+", "$+", "^?", "@A*", "@Z+", "@b*", "@B+", "@b{2}", "(?:^)*", "(^)*", "(?=a)*", "(?!a)+", "(?<=a)?", "(?:)*", "()*", "(?:)+?",
    "(?:a*)*", "(a*)*", "(a*)+", "(a*)?", "(a*){2}", "(a*){0,1}", "(?:(a*))*", "(a|b*)*", "(a?)*", "(a?){2}", "(a?){1}", "((a)|b*)*", "(?:(a)|b*)*",
    "(?=(a*))*", "(?:(a*)b)*", "(a*)*b", "(a*b)*", "(?:a|)*", "(a|)*", "(a|)+", "(|a)*", "(|a)+", "(a||b)+",
    "@", "@@", "a@", "(@", "[@", "{@", "*@", "(?#@", "@a", "@b", "@c", "@e", "@g", "@h", "@i", "@j", "@k", "@l", "@m", "@o", "@p", "@q", "@y", "@C", "@E", "@F",
    "@G", "@H", "@I", "@J", "@K", "@L", "@M", "@N", "@O", "@P", "@Q", "@R", "@T", "@U", "@V", "@X", "@Y", "@1", "@2", "@8", "@9", "@10", "@11", "@01", "@012", "@0123",
    "@07", "@077", "@0777", "@377", "@400", "@777", "@1000", "@x", "@x4", "@x41", "@x4g", "@xg4", "@x411", "@u", "@u4", "@u12", "@u123", "@u1234", "@u12345", "@u12g4",
    "@U", "@U1", "@U1234567", "@U00000041", "@U0010ffff", "@U00110000", "@Uffffffff", "@U0000d800", "@ud800", "@N", "@N{", "@N{}", "@N{x}", "@N{DIGIT ONE}",
    "@N{LATIN SMALL LETTER A}", "@N{DIGIT ONE}*", "@N{DIGIT ONE}(", "@N{DIGIT ONE}[", "(@N{DIGIT ONE}", "@N{x", "@N{x}(", "@N{x}*", "@Nx", "@N{@}}", "@N{a@}b}",
    "a(?P<n>b)(?P=n)c", "(a)(b)(c)(d)(e)(f)(g)(h)(i)(j)@10", "(a)(b)(c)(d)(e)(f)(g)(h)(i)(j)@11", "(a)@1", "(a)@2", "(a)@01", "(a)@1@1", "(a)@10", "(a)@100",
    "(a)@g", "(a)@1(", "(a(?:@1))", "(a@1)", "(a)|@1", "@1(a)", "(?:@1)(a)", "(?=(a))@1", "(?!(a))@1", "(?!(a)b)@1", "(a)*@1", "(a)?@1", "(a){0}@1",
    "(?:(a)|b)@1", "((a)|(b))@2@3", "(?i)(a)@1", "(?i:(a)@1)", "(?i:(a))@1", "(a)(?i:@1)", "(?a:(a))@1", "(?a)(a)@1", "(?s)(a)@1", "(?x)(a)@1 ", "(?x)(a)@ 1",
]:
    h(p)

# ---- other constructs and edge cases
for p in [
    "", "|", "a|", "|a", "a||b", "()", "(|)", "(?:|)", "a|b|c", "(a|b)|c", "(?:a|b)+", "a.c", "a.*c", "a.+?c", "^a", "a$", "^$", "^", "$", "@A", "@Z", "@Aa@Z", "a@Z", "@Aa",
    "[a-c]+", "[^a-c]+", "[]a]", "[^]a]", "[a-]", "[-a]", "[a-b-]", "[@d@s]", "[^@d@s]", "[@w]+", "[@W]+", "[@b]", "[a@b]", "@bx", "x@b", "@Bx", "x@B", "@b", "@B",
    "a{2}", "a{2,}", "a{,2}", "a{2,3}", "a{0}", "a{0,}", "a{,}", "a{ }", "a{", "a{x}", "{", "{}", "}", "a}", "a{1}}", "a{{1}}", "x{1}{", "]", "a]", "}{", "a{1,2}b{3}",
    "(a)(b)", "(a)|(b)", "(a)?(b)?", "(a)*", "(a)+", "(a)*?", "(?:(a)|b)*", "(a|b)*", "(a|b)*?", "((a)|(b))*", "(a)(?:b)(c)", "(?:(a))", "((a))", "(((a)))",
    "a*?", "a+?", "a??", "a{2}?", "a{2,3}?", "a{2,}?", "a{,3}?", "a*??", "a++", "a*+", "x*", "x+", "x?", "(?=a)", "(?!a)", "(?<=a)", "(?<!a)", "(?=a)b", "(?!a)b", "a(?=b)", "a(?!b)",
    "(?<=a)b", "(?<!a)b", "(?<=ab)c", "(?<=a|b)c", "(?<=a(?=b))", "(?=(a))", "(?=a)(?=b)", "(?:(?=a)a)*", "(?=a)*", "(?=a)*?", "(?=a){2}", "(?=a)?", "(?=a)+", "(?<=a)+", "(?<=a)*",
    "(?<=a){2}", "(?<!a){2}", "[a-z]{2}", "[a-z]*", "(?i)[a-z]+", "(?i)ß", "(?i)ǆ", "(?i)Σ", "(?i)ς", "(?i)µ", "(?i)ı", "(?i)İ", "(?i)ſ", "(?i)K", "(?i)ẞ", "(?i)ß+", "(?i)(?:ß)",
    "(?i)[ß]", "(?i)[ǆ]", "(?i)[ς]", "(?i)[ı]", "(?i)[İ]", "(?i)[ſ]", "(?i)[K]", "(?i)[ẞ]", "(?i)[^ß]", "(?i)[^k]", "(?i)[^K]", "(?i)[^ς]", "(?i)\\u212a", "(?i)[\\u212a]",
    "(?s).", "(?s).*", "(?m)^a$", "(?m)^$", "(?ms)^.$", "(?is)a.b", "(?im)^a$", "(?ims)^A.$", "(?msi)^A.$", "(?smi)^A.$", "(?i)(?m)a", "(?i)(?ms)a", "(?i)(?ms)(?x)a",
    "(?x)", "(?x) ", "(?x)#", "(?x)a", "(?i)", "(?m)", "(?s)", "(?a)", "(?u)", "(?x)(?i)(?m)(?s)(?a)", "(?iLm)a", "(?imsxau)a", "(?imsxaut)a", "(?imsxLu)a", "(?imsx)a",
    "(?imsx-imsx)a", "(?imsx-imsx:a)", "(?-imsx:a)", "(?imsx:a)", "(?-i:a)", "(?-ims:a)", "(?-ix:a)", "(?i-ims:a)", "(?i-s:a)", "(?-:a)", "(?i-:a)", "(?-ii:a)", "(?i-ii:a)",
    "(?-xx:a)", "(?ii:a)", "(?iii)a", "(?i)(?i)", "(?:)", "(?:)(?:)", "(?:(?:))", "(?:()|())", "a(?:)b", "a()b", "(?:a)(?:b)", "(?:a)*(?:b)+", "(?:a(?:b(?:c)))",
    "a|b|c|d", "(?:a|b|c|d)e", "(a|b|c|d)e", "(?:ab|ac)", "(?:ab|ab)", "(?:ab|a)", "(?:a|ab)", "(?:a|ab)c", "(?:a|ab)b", "(?:|a)b", "(?:a|)b", "a(?:|b)", "a(?:b|)",
    "(?:a*)*?", "(?:a*?)*", "(?:a+)+", "(?:a+?)+?", "(a+)+", "(a+)+?b", "(a+?)+b", "(?:a|aa)+", "(?:a|aa)+b", "(?:aa|a)+b", "x(?:a|aa)+?b", "(a|aa)+b",
    "(?:(a)|(b))+", "(?:(a)|(b))*", "(?:(a)|(b)){2}", "(?:(a)|(b))+c", "(?:(a)|b)+c", "(?:a|(b))+c", "(?:(a)|b)*c", "(?:a|(b))*c", "(?:(a)|b){2}", "(?:(a)|b){2,}",
    "((a)|b)+", "((a)|b)*", "((a)|b){2}", "(a)|b", "a|(b)", "(a)|(b)", "(a)(b)?", "(a)?(b)", "(a)?(b)?", "((a)?(b)?)", "((a)?)(b)", "(a?)(b?)", "(a*)(b*)", "(a*?)(b*?)",
    "\\u0061", "\\x61", "\\141", "\\0", "\\00", "\\000", "\\0000", "\\1(a)", "(a)\\1", "[\\x61-\\x7a]", "[\\141-\\172]", "[\\0-\\1]", "[\\0-\\377]", "[\\u0061-\\u007a]", "[\\U00000061-\\U0000007a]",
    "[\\a-\\f]", "[\\n-\\r]", "[\\t-\\v]", "\\a\\f\\n\\r\\t\\v", "[\\a\\f\\n\\r\\t\\v\\\\]", "\\\\", "\\.", "\\-", "\\ ", "\\#", "\\!", "\\\"", "\\'", "\\/", "\\_", "\\é", "\\é",
    "\\あ", "\\\n", "\\\t", "\\\x00", "\\\U0001f600", "a\\\nb", "\\*", "\\+", "\\?", "\\(", "\\)", "\\[", "\\]", "\\{", "\\}", "\\|", "\\^", "\\$", "\\.\\*",
]:
    HAND.append((p.replace("@", BS) if "@" in p and BS not in p else p, 0))
    if "(?" in p or p.startswith("(") or "[" in p:
        HAND.append((p.replace("@", BS) if "@" in p and BS not in p else p, I))

# ---- the cases of the request
for p, f in [
    ("(?P<n>a)(?P<n>b)", 0), ("(?P=n)", 0), ("(?L)a", 0), ("@x4", 0), ("(?au)", 0), ("(?i-i:a)", 0), ("x{4294967295}", 0), ("@w{1000}", 0), ("@w{201}", 0), ("@w{200}", 0),
    ("(?P<é>a)", 0), ("(?P<é>a)(?P=é)", 0), ("(?P<é>a)?(?(é)b|c)", 0), ("(?x) a b ", 0), ("(?x)a#c@nb", 0), ("(?x)a@ b", 0), ("(?i:a)b", 0), ("(?-i:a)b", I), ("(?s:.)", 0),
    ("(?m:^a$)", 0), ("(?ia:x)", 0), ("(?i:(?-i:a))", 0), ("(?a)@w+", 0), ("(?>a+)b", 0), ("a*+b", 0), ("a++b", 0), ("a?+b", 0), ("a{1,2}+b", 0), ("(?(1)a|b)", 0),
    ("(a)?(?(1)a|b)", 0), ("(?P<n>a)?(?(n)b|c)", 0), ("@N{DIGIT ONE}", 0), ("[@N{DIGIT ONE}]", 0), ("@N{NO SUCH NAME}", 0), ("@N", 0), ("@N{", 0),
]:
    h(p, f)


# ---- generated patterns
def gen(rnd, depth=0):
    """A valid-looking pattern from a small grammar."""
    def lit():
        return rnd.choice(["a", "b", "c", "A", "B", "k", "s", "1", "_", " ", "é", "K", "ſ", "ß", "x"])

    def cls():
        return rnd.choice(["[ab]", "[a-c]", "[^a]", "[^ab]", "[a-cA-C]", "[@w]", "[^@w]", "[@s]", "[@d]", "[a@d]", "[k]", "[@u212a]", "[a-z]", "[^a-z]", "[@s@S]"]).replace("@", BS)

    def esc():
        return rnd.choice(["@w", "@W", "@d", "@D", "@s", "@S", "@b", "@B", "@A", "@Z"]).replace("@", BS)

    def atom():
        r = rnd.random()
        if depth >= 3 or r < 0.45:
            return rnd.choice([lit, lit, cls, esc, lambda: "."])()
        pieces = [gen(rnd, depth + 1) for _ in range(rnd.choice([1, 1, 2]))]
        inner = "|".join(pieces)
        flags = rnd.choice(["i", "-i", "s", "-s", "m", "-m", "ia", "a", "u", "x", "-x", "is", "i-s", "s-i", "im-s", "au"[:1]])
        kind = rnd.choice(["cap", "cap", "ncap", "name", "la", "nla", "lb", "nlb", "atomic", "atomic", "scoped", "scoped", "scoped", "cond", "ref", "ref"])
        if kind == "cap":
            return f"({inner})"
        if kind == "ncap":
            return f"(?:{inner})"
        if kind == "name":
            return f"(?P<{rnd.choice(['n', 'm', 'é', 'x1'])}>{inner})"
        if kind == "la":
            return f"(?={inner})"
        if kind == "nla":
            return f"(?!{inner})"
        if kind == "lb":
            return f"(?<={rnd.choice(['a', 'b', '[ab]', 'ab', BS + 'w'])})"
        if kind == "nlb":
            return f"(?<!{rnd.choice(['a', 'b', '[ab]', 'ab', BS + 'w'])})"
        if kind == "atomic":
            return f"(?>{inner})"
        if kind == "scoped":
            return f"(?{flags}:{inner})"
        if kind == "cond":
            return f"(?({rnd.choice(['1', '1', '2', 'n'])}){gen(rnd, depth + 1)}{rnd.choice(['', '|' + gen(rnd, depth + 1)])})"
        return rnd.choice([BS + "1", BS + "2", "(?P=n)"])

    def quant():
        return rnd.choice(["", "", "", "", "*", "+", "?", "{1,2}", "{2}", "*?", "+?", "??", "*+", "++", "?+", "{1,2}+", "{0,1}", "{,2}", "{2,}?"])

    n = rnd.choice([1, 2, 2, 3, 4])
    out = ""
    for _ in range(n):
        out += atom() + quant()
    return out


def mutate(rnd, p):
    chars = list("()[]{}?*+|^$.-:<>=!P#, @aibmsxLu01\\".replace("@", "") ) + ["é", BS, "(?", "(?P<", "(?i:", "(?>", "(?(1)"]
    r = rnd.random()
    if not p:
        return rnd.choice(chars)
    i = rnd.randrange(len(p) + 1)
    if r < 0.35 and i < len(p):
        return p[:i] + p[i + 1:]
    if r < 0.7:
        return p[:i] + rnd.choice(chars) + p[i:]
    if i < len(p):
        return p[:i] + rnd.choice(chars) + p[i + 1:]
    return p + rnd.choice(chars)


FLAGSETS = [0, 0, 0, 0, I, S, M, X, A, I | A, I | S | M, X | I, X | A]


def generated(seed, count):
    rnd = random.Random(seed)
    out = []
    seen = set()
    while len(out) < count:
        p = gen(rnd)
        if rnd.random() < 0.45:
            for _ in range(rnd.choice([1, 1, 2])):
                p = mutate(rnd, p)
        f = rnd.choice(FLAGSETS)
        if (p, f) in seen:
            continue
        seen.add((p, f))
        out.append((p, f))
    return out


def rs_str(s):
    out = '"'
    for ch in s:
        o = ord(ch)
        if ch == '"':
            out += '\\"'
        elif ch == "\\":
            out += "\\\\"
        elif 0x20 <= o < 0x7F:
            out += ch
        else:
            out += "\\u{%x}" % o
    return out + '"'


def rs_spans(m):
    if m is None:
        return "None"
    return "Some(&[" + ", ".join("None" if s is None else f"Some(({s[0]}, {s[1]}))" for s in m) + "])"


def rs_case(pattern, flags, o):
    flags = int(flags)
    if "err" in o:
        pos = "None" if o["pos"] is None else f"Some({o['pos']})"
        return f"    ({rs_str(pattern)}, {flags}, Want::Err({rs_str(o['err'])}, {rs_str(o['msg'])}, {pos})),"
    names = ", ".join(f"({rs_str(n)}, {i})" for n, i in o["names"])
    runs = ", ".join(f"({rs_str(r[0])}, {rs_spans(r[1])}, {rs_spans(r[2])})" for r in o["runs"])
    return f"    ({rs_str(pattern)}, {flags}, Want::Ok({o['groups']}, &[{names}], &[{runs}])),"


def main():
    if sys.argv[1] == "--json":
        path, count, seed = sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
        rnd = random.Random(seed + 1)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            for p, fl in generated(seed, count):
                texts = TEXTS_FOR(rnd, p)
                f.write(json.dumps({"pattern": p, "flags": fl, "want": outcome(p, fl, texts)}) + "\n")
        return
    cases = []
    seen = set()
    for p, fl in HAND:
        if (p, fl) in seen:
            continue
        seen.add((p, fl))
        cases.append((p, fl, outcome(p, fl, hand_texts(p))))
    rnd = random.Random(7)
    n_hand = len(cases)
    for p, fl in generated(20260507, 900):
        if (p, fl) in seen:
            continue
        seen.add((p, fl))
        cases.append((p, fl, outcome(p, fl, TEXTS_FOR(rnd, p))))
    ok = sum(1 for c in cases if "err" not in c[2])
    lines = [
        "// Generated by tests/gen_python_syntax.py with Python 3.12.3: do not edit.",
        "//",
        f"// {len(cases)} patterns ({n_hand} written by hand, the rest generated), {ok} that Python compiles.",
        "",
        "use super::syntax::Want;",
        "",
        "#[rustfmt::skip]",
        "pub const SYNTAX_CASES: &[(&str, u32, Want)] = &[",
    ]
    lines += [rs_case(*c) for c in cases]
    lines.append("];")
    with open(sys.argv[1], "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


def TEXTS_FOR(rnd, pattern):
    lits = [c for c in pattern if c.isalnum()]
    pool = ["", "a", "b", "ab", "ba", "aab", "abab", "a b", "A", "B", "aB", "Ab", "1", "a1_", "\n", "a\n", "é", "K", "k", "K", "ſ", "s",
            "ac", "abc", "bc", "c", "aa", "bb", "x", " ", "a\nb", "ab\n", "AB", "kK", "ß"]
    texts = rnd.sample(pool, 5)
    if lits:
        texts.append("".join(rnd.choice(lits) for _ in range(rnd.randint(1, 4))))
    return list(dict.fromkeys(texts))


main()
