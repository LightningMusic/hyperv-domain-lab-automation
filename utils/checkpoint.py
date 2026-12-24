"""
utils/checkpoint.py
Step-level persistence so a failed deployment can resume where it left off.
Uses a path relative to this file's location (project-agnostic).
"""
import json
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def checkpoint_file() -> Path:
    """logs/deployment_state.json for the default lab; logs/<lab_id>/deployment_state.json for every other lab
    on the host, so one lab's half-finished build never makes another lab skip a step."""
    import config_loader as cl
    sub = cl.lab_subdir()
    return _PROJECT_ROOT / "logs" / sub / "deployment_state.json" if sub else _PROJECT_ROOT / "logs" / "deployment_state.json"


def load_state() -> dict:
    path = checkpoint_file()
    if not path.exists():
        return {}
    try:
        with open(path, "r") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def save_state(state: dict):
    path = checkpoint_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(state, f, indent=4)


def is_completed(step: str) -> bool:
    return bool(load_state().get(step, False))


def mark_completed(step: str):
    state = load_state()
    state[step] = True
    save_state(state)


def reset_state():
    path = checkpoint_file()
    if path.exists():
        path.unlink()
    print("[CHECKPOINT] State reset.")


def run_step(step_name: str, func):
    """Execute func only if step_name has not been marked completed."""
    print(f"\n[STEP] {step_name}")
    if is_completed(step_name):
        print(f"[SKIP] {step_name} already completed.")
        return
    func()
    mark_completed(step_name)
    print(f"[DONE] {step_name}")