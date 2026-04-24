from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PipelineConfig:
    root_dir: Path = Path(__file__).resolve().parents[1]

    @property
    def data_dir(self) -> Path:
        return self.root_dir / "storage" / "data"

    @property
    def origin_pdf_dir(self) -> Path:
        return self.data_dir / "origin_pdf"

    @property
    def origin_svg_dir(self) -> Path:
        return self.data_dir / "origin_svg"

    @property
    def origin_bbox_svg_dir(self) -> Path:
        return self.data_dir / "origin_bbox_svg"

    @property
    def result_dir(self) -> Path:
        return self.data_dir / "result"


pipeline_conf = PipelineConfig()
