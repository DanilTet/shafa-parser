from dataclasses import dataclass, field


@dataclass
class Product:
    title: str
    price: str
    description: str
    condition: str
    brand: str
    original_url: str = ""
    characteristics: dict = field(default_factory=dict)
    downloaded_images: list = field(default_factory=list)
    product_id: str | None = None
    catalog_slug: str | None = None
    catalog_id: int | None = None
    brand_id: int | None = None
    condition_enum: str | None = None
    size_ids: list[int] = field(default_factory=list)
    color_ids: list[int] = field(default_factory=list)
    characteristic_choice_ids: list[int] = field(default_factory=list)
