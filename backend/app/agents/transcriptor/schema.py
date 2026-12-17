from pydantic import BaseModel, Field


class Transcripcion(BaseModel):
    """The model's literal transcription of the page images (prompt_v1)."""

    texto: str = Field(max_length=60_000)
    ilegible: bool  # true when the pages cannot be read at all
