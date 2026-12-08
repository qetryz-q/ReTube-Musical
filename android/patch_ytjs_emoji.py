import os, re

PROP_CLASS_MAP = {
    "L": r"a-zA-Z\u00C0-\u024F\u0400-\u04FF",
    "Letter": r"a-zA-Z\u00C0-\u024F\u0400-\u04FF",
    "Ll": r"a-z\u0430-\u044F",
    "Lu": r"A-Z\u0410-\u042F",
    "N": r"0-9",
    "Number": r"0-9",
    "Nd": r"0-9",
    "P": r"\x21-\x2F\x3A-\x40\x5B-\x60\x7B-\x7E",
    "Punctuation": r"\x21-\x2F\x3A-\x40\x5B-\x60\x7B-\x7E",
    "Z": r"\s",
    "Separator": r"\s",
    "S": r"\u2600-\u27BF",
    "Symbol": r"\u2600-\u27BF",
    "M": r"\u0300-\u036F",
    "Mark": r"\u0300-\u036F",
    "Emoji": r"\u2600-\u27BF",
    "Extended_Pictographic": r"\u2600-\u27BF",
    "ASCII": r"\x00-\x7F",
    "ID_Start": r"a-zA-Z_$",
    "ID_Continue": r"a-zA-Z0-9_$",
}

def strip_unicode_props(code):
    def repl_in_brackets(m):
        inner = m.group(0)
        if r"\p{" not in inner and r"\P{" not in inner:
            return inner
        inner = re.sub(r"\\p\{([^}]+)\}", lambda pm: PROP_CLASS_MAP.get(pm.group(1), r"\w"), inner)
        inner = re.sub(r"\\P\{([^}]+)\}", lambda pm: r"\W", inner)
        return inner

    out = re.sub(r"\[(?:\\.|[^\]\\\r\n])*\]", repl_in_brackets, code)
    out = re.sub(r"\\p\{([^}]+)\}", lambda pm: "[" + PROP_CLASS_MAP.get(pm.group(1), r"\w") + "]", out)
    out = re.sub(r"\\P\{([^}]+)\}", lambda pm: r"\W", out)
    return out

root = "mytube/node_modules"
patched = 0
for dp, _, fns in os.walk(root):
    for fn in fns:
        if not fn.endswith((".js", ".mjs", ".cjs")):
            continue
        fp = os.path.join(dp, fn)
        with open(fp, "r", encoding="utf-8", errors="ignore") as f:
            s = f.read()
        if r"\p{" not in s and r"\P{" not in s:
            continue
        ns = strip_unicode_props(s)
        if ns != s:
            with open(fp, "w", encoding="utf-8") as f:
                f.write(ns)
            patched += 1
            print("Patched Unicode props in:", fp)

print("Total patched files in mytube/node_modules:", patched)
