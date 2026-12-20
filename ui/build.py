"""Builds the self-contained single-file MCP App HTML by inlining @modelcontextprotocol/ext-apps."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TEMPLATE_PATH = ROOT / "card.template.html"
DEFAULT_BUNDLE_PATH = ROOT / "ext-apps.bundle.js"
DEFAULT_OUTPUT_PATH = ROOT / "card.html"


def inline_sdk(sdk_js: str) -> str:
    match = re.search(r"export\s*\{([^}]+)\}\s*;?\s*$", sdk_js)
    if not match:
        raise RuntimeError("Could not find trailing export { ... } block in ext-apps.bundle.js")

    wanted = {
        "App",
        "applyDocumentTheme",
        "applyHostStyleVariables",
        "McpUiOpenLinkResultSchema",
    }
    bindings: list[str] = []
    for raw_item in match.group(1).split(","):
        item = raw_item.strip()
        if not item:
            continue
        if " as " in item:
            local_name, exported_name = [p.strip() for p in item.split(" as ", 1)]
        else:
            local_name = exported_name = item
        if exported_name in wanted:
            bindings.append(f"const {exported_name} = {local_name};")

    missing = wanted - {b.split()[1] for b in bindings}
    if missing:
        raise RuntimeError(f"Missing expected exports from SDK bundle: {sorted(missing)}")

    body = sdk_js[: match.start()].rstrip()
    # Prevent accidental </script> termination inside inline HTML script tags
    body = body.replace("</script>", "<\\/script>")
    return f"{body}\n" + "\n".join(bindings) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bundle", default=str(DEFAULT_BUNDLE_PATH))
    parser.add_argument("--out", default=str(DEFAULT_OUTPUT_PATH))
    args = parser.parse_args()

    bundle_path = Path(args.bundle)
    output_path = Path(args.out)

    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    sdk_js = bundle_path.read_text(encoding="utf-8")
    inlined = inline_sdk(sdk_js)
    marker = "/* __EXT_APPS_SDK__ */"
    if marker not in template:
        raise RuntimeError(f"Marker {marker!r} not found in {TEMPLATE_PATH}")
    html = template.replace(marker, inlined, 1)
    output_path.write_text(html, encoding="utf-8")
    print(f"Built {output_path} ({output_path.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
