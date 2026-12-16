"""Language defaults for new studies and compatibility with Japanese study logs."""

LANGUAGES = {"en": "English", "ja": "Japanese"}
DEFAULT_LANGUAGE = "en"


def validate_language(value):
    if not isinstance(value, str) or value not in LANGUAGES:
        raise ValueError("Choose a language: en or ja.")
    return value


def study_language(run):
    # Runs created before the language option used Japanese throughout.
    return run.get("language", "ja")


def add_language_option(parser):
    parser.add_argument("--lang", "--language", dest="language", choices=LANGUAGES,
                        default=DEFAULT_LANGUAGE, help="English (en, default) or Japanese (ja)")
