import os
import time


def main() -> None:
    interval = int(os.environ.get("INTERVAL", "2"))
    while True:
        print("working", flush=True)
        time.sleep(interval)


if __name__ == "__main__":
    main()
