import argparse
from http.server import ThreadingHTTPServer

from .server import Desk, Handler, Sandbox


def main():
    parser = argparse.ArgumentParser(description="UK sold-out rep desk")
    parser.add_argument("--offline", action="store_true", help="Save outcomes only on this computer")
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", 8000), Handler) as server:
        server.desk = Desk(None if args.offline else Sandbox())
        print("UK rep desk at http://127.0.0.1:8000", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
