#!/usr/bin/env python3
import argparse
import re
import sys
from pathlib import Path

HTTP_VERBS = {"get": "GET", "post": "POST", "put": "PUT", "delete": "DELETE", "patch": "PATCH", "webSocket": "GET"}
TOKEN_PATTERN = re.compile(
    r'(?P<string>"""[\s\S]*?"""|"(?:\\.|[^"\\\n])*")'
    r"|(?P<line_comment>//[^\n]*)"
    r"|(?P<block_comment>/\*[\s\S]*?\*/)"
    r"|(?P<open_brace>\{)"
    r"|(?P<close_brace>\})"
    r"|(?P<open_paren>\()"
    r"|(?P<dot>\.)"
    r"|(?P<identifier>[A-Za-z_]\w*)"
)
ROUTE_FUNCTION_PATTERN = re.compile(r"fun\s+Route\.(\w+)\s*\(")
DOCUMENTED_ENDPOINT_PATTERN = re.compile(r"^###\s+(GET|POST|PUT|DELETE|PATCH)\s+`([^`]+)`", re.MULTILINE)
PATH_PARAMETER_PATTERN = re.compile(r"\{[^}]*\}")


def normalize_path(path):
    joined_path = "/" + "/".join(segment for segment in path.split("/") if segment)
    return PATH_PARAMETER_PATTERN.sub("{}", joined_path)


def join_paths(*paths):
    return "/".join(path.strip("/") for path in paths if path and path.strip("/"))


def tokenize(source_text):
    tokens = []
    for match in TOKEN_PATTERN.finditer(source_text):
        kind = match.lastgroup
        if kind in ("line_comment", "block_comment"):
            continue
        tokens.append((kind, match.group(), match.start()))
    return tokens


def string_literal_value(token_text):
    if token_text.startswith('"""'):
        return token_text[3:-3]
    return token_text[1:-1]


def scan_routes_file(source_text):
    route_function_starts = {match.start(): match.group(1) for match in ROUTE_FUNCTION_PATTERN.finditer(source_text)}
    tokens = tokenize(source_text)
    frame_stack = []
    pending_function_name = None
    pending_prefix = None
    endpoint_records = []
    call_records = []

    def current_owner():
        for frame in reversed(frame_stack):
            if frame["function"] is not None:
                return frame["function"]
        return None

    def current_prefix():
        prefix = ""
        for frame in frame_stack:
            if frame["function"] is not None:
                prefix = ""
            prefix = join_paths(prefix, frame["prefix"])
        return prefix

    for index, (kind, text, position) in enumerate(tokens):
        if kind == "identifier" and text == "fun":
            for function_start, function_name in route_function_starts.items():
                if function_start == position:
                    pending_function_name = function_name
            continue
        if kind == "open_brace":
            frame_stack.append({"function": pending_function_name, "prefix": pending_prefix or ""})
            pending_function_name = None
            pending_prefix = None
            continue
        if kind == "close_brace":
            if frame_stack:
                frame_stack.pop()
            continue
        if kind != "identifier":
            continue
        previous_kind = tokens[index - 1][0] if index > 0 else None
        if previous_kind == "dot":
            continue
        next_token = tokens[index + 1] if index + 1 < len(tokens) else None
        token_after_next = tokens[index + 2] if index + 2 < len(tokens) else None
        path_argument = None
        if next_token and next_token[0] == "open_paren" and token_after_next and token_after_next[0] == "string":
            path_argument = string_literal_value(token_after_next[1])
        if text == "route" and path_argument is not None:
            pending_prefix = path_argument
            continue
        if text == "staticFiles" and path_argument is not None:
            endpoint_records.append((current_owner(), "GET", join_paths(current_prefix(), path_argument, "{file}")))
            continue
        if text in HTTP_VERBS:
            opens_block_directly = next_token is not None and next_token[0] == "open_brace"
            if path_argument is not None or opens_block_directly:
                endpoint_records.append((current_owner(), HTTP_VERBS[text], join_paths(current_prefix(), path_argument or "")))
            continue
        if next_token and next_token[0] == "open_paren":
            call_records.append((current_owner(), current_prefix(), text))
    return endpoint_records, call_records, set(route_function_starts.values())


def collect_server_endpoints(api_directory):
    all_endpoint_records = []
    all_call_records = []
    route_function_names = set()
    for kotlin_file in sorted(api_directory.glob("*.kt")):
        endpoint_records, call_records, function_names = scan_routes_file(kotlin_file.read_text(encoding="utf-8"))
        all_endpoint_records.extend(endpoint_records)
        all_call_records.extend(call_records)
        route_function_names |= function_names

    prefixes_by_function = {None: {""}}
    changed = True
    while changed:
        changed = False
        for caller, prefix_inside_caller, callee in all_call_records:
            if callee not in route_function_names:
                continue
            for caller_prefix in prefixes_by_function.get(caller, set()):
                callee_prefix = join_paths(caller_prefix, prefix_inside_caller)
                known_prefixes = prefixes_by_function.setdefault(callee, set())
                if callee_prefix not in known_prefixes:
                    known_prefixes.add(callee_prefix)
                    changed = True

    server_endpoints = set()
    for owner, method, relative_path in all_endpoint_records:
        for owner_prefix in prefixes_by_function.get(owner, set()):
            server_endpoints.add((method, normalize_path(join_paths(owner_prefix, relative_path))))
    return server_endpoints


def collect_documented_endpoints(docs_directory):
    documented_endpoints = {}
    for markdown_file in sorted(docs_directory.rglob("*.md")):
        for method, path in DOCUMENTED_ENDPOINT_PATTERN.findall(markdown_file.read_text(encoding="utf-8")):
            documented_endpoints.setdefault((method, normalize_path(path)), markdown_file)
    return documented_endpoints


def load_ignored_endpoints(ignore_file):
    if ignore_file is None or not ignore_file.exists():
        return set()
    ignored_endpoints = set()
    for line in ignore_file.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            method, path = line.split(None, 1)
            ignored_endpoints.add((method.upper(), normalize_path(path)))
    return ignored_endpoints


def main():
    script_directory = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="Compare the Ambrosia server routes with the documented API endpoints.")
    parser.add_argument("ambrosia_path", type=Path, help="Path to a checkout of olympus-btc/ambrosia")
    parser.add_argument("--docs", type=Path, default=script_directory.parent / "docs" / "API", help="Documentation directory to scan")
    parser.add_argument("--ignore", type=Path, default=script_directory / "api_coverage_ignore.txt", help="File with endpoints to skip")
    arguments = parser.parse_args()

    api_directory = arguments.ambrosia_path / "server" / "app" / "src" / "main" / "kotlin" / "pos" / "ambrosia" / "api"
    if not api_directory.is_dir():
        print(f"Server routes not found at {api_directory}", file=sys.stderr)
        return 2
    if not arguments.docs.is_dir():
        print(f"Documentation not found at {arguments.docs}", file=sys.stderr)
        return 2

    ignored_endpoints = load_ignored_endpoints(arguments.ignore)
    server_endpoints = collect_server_endpoints(api_directory) - ignored_endpoints
    documented_endpoints = collect_documented_endpoints(arguments.docs)
    documented_endpoint_keys = set(documented_endpoints) - ignored_endpoints

    undocumented_endpoints = sorted(server_endpoints - documented_endpoint_keys, key=lambda endpoint: (endpoint[1], endpoint[0]))
    nonexistent_endpoints = sorted(documented_endpoint_keys - server_endpoints, key=lambda endpoint: (endpoint[1], endpoint[0]))

    print(f"Server endpoints: {len(server_endpoints)}")
    print(f"Documented endpoints: {len(documented_endpoint_keys)}")
    print(f"Documented and present: {len(server_endpoints & documented_endpoint_keys)}")
    print()
    print(f"Undocumented ({len(undocumented_endpoints)}):")
    for method, path in undocumented_endpoints:
        print(f"  {method:6} {path}")
    print()
    print(f"Documented but not in the server ({len(nonexistent_endpoints)}):")
    for method, path in nonexistent_endpoints:
        source_file = documented_endpoints[(method, path)]
        print(f"  {method:6} {path}  ({source_file.relative_to(arguments.docs)})")

    return 1 if undocumented_endpoints or nonexistent_endpoints else 0


if __name__ == "__main__":
    sys.exit(main())
