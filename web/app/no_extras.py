"""What the app does when there's no extras/ folder (see features.py)."""

# Station settings the extras add: column -> value for a new station
STATION_DEFAULTS: dict = {}
STATION_LABELS: dict = {}               # column -> name on the Activity page
METADATA_TYPES: list = []               # (type, label): track info read from an API address
ACTIVITY_GROUPS: dict = {}              # extra filters on the Activity page
CSV_COLUMNS: list = []                  # (heading, column of song_cols) in the search CSV


def routers() -> list:
    return []


def start() -> None:
    """Called once as each web worker starts."""


# ------------------------------------------------------------------ stations

def parse_station(form) -> dict:
    """The extras' own fields from the station form."""
    return {}


def save_station(name: str, fields: dict, changed=()) -> None:
    """Store them. `changed` names the settings an edit changed."""


def station_context(request, station: dict) -> dict:
    """More for the station's page."""
    return {}


def player_context(station: str) -> dict:
    """More for the player page and its script."""
    return {}


def describe(action: str, detail: dict) -> tuple[str, str] | None:
    """(icon, sentence) for an extras' action on the Activity page."""
    return None


# ------------------------------------------------------------------ tracks

def song_cols(t: str = "t") -> str:
    """Song details for a row of tracks: here, only what the row itself has."""
    return ("NULL::text AS song_artist, NULL::text AS song_title, NULL::text AS song_album, "
            f"{t}.spotify->>'image' AS song_image ")


def song_join(t: str = "t") -> str:
    return ""


def label(row: dict) -> str:
    return row.get("title") or ""


def search_match(name: str, pattern: str) -> tuple[str, dict]:
    """("OR ...", params) for more ways a LIKE pattern can match t. Its
    parameters' names start with `name`."""
    return "", {}


def song_filter(song: str) -> tuple[str, dict] | None:
    """(where, params) for every text belonging to one song."""
    return None


def hidden_sql(title_sql: str, station_sql: str) -> str:
    return "false"
