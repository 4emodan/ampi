# Regenerates tests/common/python_cases.rs with the reference Python (3.12.x via uv in WSL):
#   python gen_python_cases.py common/python_cases.rs   (then cargo fmt: the file is committed formatted)
import sys
import re
I,M,S=re.I,re.M,re.S
def rs(s):
    out='"'
    for ch in s:
        o=ord(ch)
        if ch=='"': out+='\\"'
        elif ch=='\\': out+='\\\\'
        elif 0x20<=o<0x7f: out+=ch
        else: out+='\\u{%x}'%o
    return out+'"'
def shape(m):
    if m is None: return "None"
    g=",".join("None" if x is None else "Some(%s)"%rs(x) for x in m.groups())
    return "Some((%d, %d, &[%s]))"%(m.start(),m.end(),g)
cases=[]
def add(p,f,texts):
    for t in texts: cases.append((p,f,t))
add(r"^a$",0,["a","a\n","a\n\n","\na","a\r\n"])
add(r"^a$",M,["b\na\nc","a\n","x\na","b\na\n"])
add(r"a$",0,["a\n","ba\n","a\nb"])
add(r"(?m)^$",0,["","\n","a\n\nb","a\n"])
add(r"\bfoo\b",0,["a foo b","xfoox","foo_","\u00e9foo","foo\u00e9","foo\u0663","foo\u0301","foo.","\u00b2foo"])
add(r"\B",0,["","a"," ","a b","\n"])
add(r"\b",0,["","a"," ","!a"])
add(r"(?i)k",0,["\u212a","K","\u017f"])
add(r"(?i)\u212a",0,["k","K"])
add(r"(?i)s",0,["\u017f","S"])
add(r"(?i)ss",0,["\u00df","\u017f\u017f","sS"])
add(r"(?i)i",0,["\u0130","\u0131","I"])
add(r"(?i)\u0131",0,["I","i","\u0130"])
add(r"(?i)[a-z]+",0,["\u212a\u017f","\u0130\u0131x"])
add(r"(?i)[^a-z]+",0,["\u212a","\u0130","\u00e9"])
add(r"(?i)\u03c3+",0,["\u03c2\u03a3\u03c3"])
add(r"(?i)\u03c2",0,["\u03a3","\u03c3"])
add(r"(?i)\u0432",0,["\u1c80","\u0412"])
add(r"(?i)\b\u043e\u043f\u0430\u0441\u043d\u043e\b",0,["\u041e\u041f\u0410\u0421\u041d\u041e","x \u041e\u043f\u0430\u0441\u043d\u043e!"])
add(r"(?i)\u00df",0,["\u1e9e","SS"])
add(r"(?i)[\U00010400]",0,["\U00010428"])
add(r"(a)\1",0,["aa","ab","aaa"])
add(r"(a|b)\1",0,["ab","bb"])
add(r"(?P<x>a)(?P=x)",0,["aa","a"])
add(r"(a)?b\1",0,["b","ab","aba"])
add(r"(?<=a)b",0,["ab","cb","b"])
add(r"(?<!a)b",0,["ab","cb","b"])
add(r"a(?=b)",0,["ab","ac"])
add(r"a(?!b)",0,["ab","ac","a"])
add(r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])",0,["x *y* z","*y*","a*y*","**y**","*y z*"])
add(r"(?<![\w_])_(?=[^\s_])(.+?)(?<=[^\s_])_(?![\w_])",0,["_a_","snake_case_x","x _a b_ y"])
add(r"(?s)a.c",0,["a\nc","abc"])
add(r"a.c",0,["a\nc","abc","a\rc"])
add(r".+?x",0,["aaxbbx"])
add(r"\w",0,["\u00b2","\u0301","\u00bd","_","\u2160","\u0663","\u200b","\u00aa","\u3007","\U0001d7ce"])
add(r"\d",0,["\u0663","\u00b2","\u2160","\uff11"])
add(r"\s",0,["\x1c","\x1f","\x85","\xa0","\u200b","\u2028","\ufeff","\u180e","\u3000"])
add(r"[^\s{}]+",0,["ab{c}","\u3000x\u00a0y"])
add(r"[\w-]+",0,["a-b c","\u00e9_x-"])
add(r"[a\-z]+",0,["a-z b"])
add(r"[\b]",0,["\x08","b"])
add(r"[\x41-\x43]+",0,["ABCD"])
add(r"\101\x42\u0043\U00000044",0,["ABCD"])
add(r"[]a]+",0,["a]a"])
add(r"[^]a]+",0,["a]bc"])
add(r"a{,3}",0,["aaaaa"])
add(r"a{2,}",0,["a","aaaa"])
add(r"a{}",0,["a{}","a"])
add(r"a{1,2",0,["a{1,2","a"])
add(r"x{0}y",0,["xy","y"])
add(r"(a|ab)(c|bcd)(d*)",0,["abcd"])
add(r"(a*)+",0,["aaa"])
add(r"(a+|b)*",0,["ab"])
add(r"(a)|b",0,["b","a"])
add(r"(?:(a)|b)+",0,["ab","ba"])
add(r"(?i)(?P<w>\w+)@(?P<d>\w+)\.com",0,["x JOE@EXAMPLE.COM y"])
add(r"\Aab\Z",0,["ab","ab\n"])
add(r"(?s)(?i)a.",0,["A\n"])
add(r"(?im)^a$",0,["x\nA\ny"])
add(r"https?://[^\s*]+",0,["see https://a.b/c*d"])
add(r"(^|[\s/])(browse|info|checkout|payment)([\s:]|$)",0,["/info","go checkout:","info\n","x info\n"])
add(r"\x00(\d+)\x00",0,["a\x0012\x00b"])
add(r"[\U0001f600-\U0001f64f]+",0,["a\U0001f600\U0001f601b"])
add(r"\U0001f600",0,["x\U0001f600"])
add(r"\u00e9+",0,["e\u0301\u00e9\u00e9"])
add(r"(?<=\S)[.\u2024\u3002](?=\S)",0,["a.b","a. b","a\u2024b","a\u3002"])
with open(sys.argv[1] if len(sys.argv) > 1 else "cases.rs","w",encoding="utf-8") as fh:
    fh.write("/// (pattern, flags, text, search result as Python 3.12.3 gives it: start, end, groups)\n")
    fh.write("pub type SearchCase = (&'static str, u32, &'static str, Option<(usize, usize, &'static [Option<&'static str>])>);\n")
    fh.write("pub const SEARCH_CASES: &[SearchCase] = &[\n")
    for p,f,t in cases:
        r=re.compile(p,f)
        fh.write("    (%s, %d, %s, %s),\n"%(rs(p),f,rs(t),shape(r.search(t))))
    fh.write("];\n")
    # also fullmatch and match for a few
    fm=[(r"a|ab","ab"),(r"a*?","aaa"),(r"(a|ab)(c|bcd)(d*)","abcd"),(r"(a*)(a*)","aaa"),(r"a$","a\n"),(r"a$\n","a\n"),(r"(?:a|ab)c?","abc"),(r"\w+\b","ab c"),(r"(?s).+","a\nb"),(r".+","a\nb")]
    fh.write("pub type FullCase = (&'static str, &'static str, Option<(usize, usize, &'static [Option<&'static str>])>);\n")
    fh.write("pub const FULLMATCH_CASES: &[FullCase] = &[\n")
    for p,t in fm:
        fh.write("    (%s, %s, %s),\n"%(rs(p),rs(t),shape(re.compile(p).fullmatch(t))))
    fh.write("];\n")
    # sub / finditer / split
    subs=[(r"[^\w.\-]+",0,"_","a b/c.d-e \u00e9\u0301!! "),(r"\s+",0," ","a \t\n b\u00a0\u3000c"),(r"(\d+)-(\d+)",0,r"\2-\1","1-2 33-44"),(r"(?P<a>x)(y)?",0,r"[\g<a>|\2|\g<0>]","xy x"),(r"o",0,r"\\n","foo"),(r"o",0,r"\t","fo"),(r"a",0,r"\&","a"),(r"b+",I,"<\\g<0>>","aBbbA b"),(r"(?<![\w/)])/(?=[A-Za-z])",0,"/ ","/cmd a/b (x)/y"),(r"@(?=\w)",0,"@\u200b","@user a@ @1"),(r"\bhttp(s?)://",I,r"hxxp\1://","HTTP://a https://b"),(r"\x00(\d+)\x00",0,"<\\1>","a\x0012\x00b\x007\x00"),(r"[\x00-\x08\x0b-\x1f\x7f]",0," ","a\x00b\x01\x1fc\td\x7f")]
    fh.write("pub type SubCase = (&'static str, u32, &'static str, &'static str, &'static str);\n")
    fh.write("pub const SUB_CASES: &[SubCase] = &[\n")
    for p,f,rep,t in [(a,b,c,d) for a,b,c,d in subs]:
        fh.write("    (%s, %d, %s, %s, %s),\n"%(rs(p),f,rs(rep),rs(t),rs(re.compile(p,f).sub(rep,t))))
    fh.write("];\n")
    its=[(r"\d+","a1b22c333"),(r"(a)(b)?","ab a ab"),(r"\w+","hi there, \u00e9\u00e8!"),(r"```([\w+#.-]*)[ \t]*\n(.*?)```","x\n```py\na\n```\n```\nb\n```"),(r"^\s*SEND_FILE:\s*(.+?)\s*$","SEND_FILE: a\nb\n  SEND_FILE:c  \n"),(r"\{\{\s*((?:item|steps|run|watcher)(?:\.[A-Za-z0-9_-]{1,40}){0,6})\s*\}\}","{{ item.a }} {{steps.x.y}} {{ bad }} {{run}}"),(r"a|b|ab","abab"),(r"\u212a","\u212aK")]
    fh.write("pub type IterCase = (&'static str, u32, &'static str, &'static [(usize, usize, &'static [Option<&'static str>])]);\n")
    fh.write("pub const FINDITER_CASES: &[IterCase] = &[\n")
    for p,t in its:
        f = M if p.startswith("^") else 0
        ms=list(re.compile(p,f).finditer(t))
        body=", ".join("(%d, %d, &[%s])"%(m.start(),m.end(),",".join("None" if x is None else "Some(%s)"%rs(x) for x in m.groups())) for m in ms)
        fh.write("    (%s, %d, %s, &[%s]),\n"%(rs(p),f,rs(t),body))
    fh.write("];\n")
    sp=[(r"[\s:]","a b:c  d"),(r"[\s:]","ns:cmd arg"),(r",\s*","a, b,c")]
    fh.write("pub const SPLIT_CASES: &[(&str, &str, &[&str])] = &[\n")
    for p,t in sp:
        parts=re.compile(p).split(t)
        fh.write("    (%s, %s, &[%s]),\n"%(rs(p),rs(t),", ".join(rs(x) for x in parts)))
    fh.write("];\n")
print(len(cases))
