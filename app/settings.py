"""Settings that each server changes by command, kept across restarts"""
import json
import pathlib

# The music folder, because it is the one that is already mounted as a volume
FOLDER = "./music"


def load(name):
    """Return {guild id: number}, or nothing if it was never saved or is damaged"""
    path = pathlib.Path(FOLDER, f"{name}.json")
    try:
        saved = json.loads(path.read_text())
        return {int(guild_id): int(value) for guild_id, value in saved.items()}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"Error reading {name}, starting without it: {e}")
        try:
            path.replace(f"{path}.bad")  # or the next save would erase every server's setting
        except OSError as problem:
            print(f"Error keeping {name}: {problem}")
        return {}


def save(name, values):
    """Save the values. Returns what to add to the reply: a warning if it failed."""
    path = pathlib.Path(FOLDER, f"{name}.json")
    temporary = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Replacing the file in one step means a crash cannot leave half of it
        temporary.write_text(json.dumps(values))
        temporary.replace(path)
    except OSError as e:
        print(f"Error saving {name}: {e}")
        return " I couldn't save it, so it only lasts until the bot restarts."
    return ""
