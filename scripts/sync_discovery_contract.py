"""Sync the backend-owned contract into this crawler checkout; --check detects drift."""
import argparse
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend-root", required=True, type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    crawler = Path(__file__).resolve().parents[1]
    backend = args.backend_root.resolve()
    source = backend / "src/main/resources/contracts/creator-discovery-v1.json"
    content = source.read_bytes()
    artifacts = {
        crawler / "app/contracts/creator-discovery-v1.json": content,
    }
    for path, expected in artifacts.items():
        if args.check:
            if not path.exists() or path.read_bytes() != expected:
                raise SystemExit(f"Discovery contract drift: {path}")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(expected)
    print("Discovery contract artifacts match" if args.check else "Discovery contract artifacts synchronized")


if __name__ == "__main__":
    main()
