import os

root = "mytube/node_modules/youtubei.js"
patched = 0
for dp, _, fns in os.walk(root):
    for fn in fns:
        if not fn.endswith((".js", ".mjs", ".cjs")):
            continue
        fp = os.path.join(dp, fn)
        with open(fp, "r", encoding="utf-8", errors="ignore") as f:
            s = f.read()
        ns = s.replace(r"/^(?:\p{Emoji}|\u200d)+$/u", r"/^(?:[\u{1F000}-\u{1FAFF}\u2600-\u27BF\uFE0F]|\u200d)+$/u")
        ns = ns.replace(r"\p{Emoji}", r"[\u2600-\u27BF]")
        ns = ns.replace(r"\p{Extended_Pictographic}", r"[\u2600-\u27BF]")
        if ns != s:
            with open(fp, "w", encoding="utf-8") as f:
                f.write(ns)
            patched += 1
            print("Patched Emoji regex in:", fp)
print("Total patched youtubei.js files:", patched)
