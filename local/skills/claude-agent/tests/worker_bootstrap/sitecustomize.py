import os
from pathlib import Path
import sys
import traceback


if Path(sys.argv[0]).name == "_sdk.py":
    try:
        import claude_agent_sdk
        from sdk_scenarios import query

        claude_agent_sdk.query = query
    except Exception:
        # a broken fixture must never fall through to a live query
        traceback.print_exc()
        os._exit(70)

if Path(sys.argv[0]).name == "_supervisor.py":
    try:
        if os.environ.get("ADAPTER_TEST_RESULT_SAVE_ERROR"):
            sys.path.insert(0, str(Path(sys.argv[0]).resolve().parent))
            import _wait

            sys.path.pop(0)
            save = _wait.save

            def fail_result_save(path, data):
                if path.name == "result.json":
                    raise OSError("test result retention failure")
                return save(path, data)

            _wait.save = fail_result_save
        if marker := os.environ.get("ADAPTER_TEST_WAIT_ACCEPT"):
            import socket

            accept = socket.socket.accept
            accepted_count = 0

            def record_accept(connection, *args):
                global accepted_count
                client = accept(connection, *args)
                accepted_count += 1
                completed = Path(f"{marker}.{accepted_count}")
                pending = Path(f"{completed}.tmp")
                pending.write_text(str(os.getpid()))
                os.replace(pending, completed)
                return client

            socket.socket.accept = record_accept
    except Exception:
        traceback.print_exc()
        os._exit(70)
