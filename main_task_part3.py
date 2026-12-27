# main_task_part3.py
# Final execution controller
#
# This file controls the execution order:
# 1. Run the main task
# 2. Handle unexpected errors
# 3. Ensure external devices are stopped safely

from main_task_part1 import stop_devices, finish_registered_session
import traceback


def run():
    try:
        import main_task_part2  # noqa: F401 - importing starts the experiment

    except SystemExit:
        finish_registered_session("aborted", "Experiment exited before normal completion")
        raise

    except Exception as e:
        finish_registered_session("failed", f"{type(e).__name__}: {e}")
        print("Experiment stopped because of error:")
        print(e)
        traceback.print_exc()

    finally:
        try:
            stop_devices()
        except Exception as e:
            print("Device shutdown error:")
            print(e)


if __name__ == "__main__":
    run()
