from pathlib import Path

from app import create_app


app = create_app(Path(__file__).with_name("config.json"))
