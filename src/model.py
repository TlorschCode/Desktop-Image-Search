import torch
from PIL import Image
from transformers import AutoProcessor, AutoModel
import hashlib
import os
from pillow_heif import register_heif_opener
import pillow_jxl

register_heif_opener()

MODEL_ID = "google/siglip2-base-patch16-224"


class ImageInfo():
    """
    path, width, height, file_size, embedding, format, sha256
    """
    def __init__(self, path, width, height, file_size, format, embedding, sha256):
        self.path = path
        self.width = width
        self.height = height
        self.format = format
        self.file_size = file_size
        self.sha256 = sha256
        
        self.embedding = embedding

    def as_tuple(self, embedding2bytes=True) -> tuple:
        if embedding2bytes:
            return (self.path, self.width, self.height, self.file_size, self.format, self.embedding.detach().cpu().numpy().astype("float32").tobytes(), self.sha256)
        else:
            return (self.path, self.width, self.height, self.file_size, self.format, self.embedding, self.sha256)



class ImageIndexer():
    def __init__(self):
        self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        print(f"Using device: {self.device}")

        self.processor = AutoProcessor.from_pretrained(
            MODEL_ID,
            local_files_only=True
        )
        
        self.model = AutoModel.from_pretrained(
            MODEL_ID,
            local_files_only=True
        ).to(self.device)
        
        self.model.eval()

    def index_image(self, image_path: str) -> ImageInfo:
        # Load an image
        image = Image.open(image_path)
        width, height = image.size
        format = image.format
        image = image.convert("RGB")
    
        inputs = self.processor(
            images=image,
            return_tensors="pt"
        ).to(self.device)
    
        # Generate image embedding
        with torch.inference_mode():
            features = self.model.get_image_features(**inputs)
            # Handle Transformers versions returning a model output
            if not isinstance(features, torch.Tensor):
                features = features.pooler_output
            # normalize I think
            features = torch.nn.functional.normalize(features, dim=-1)
        
        with open(image_path, "rb") as file:
            sha256 = hashlib.file_digest(file, "sha256").hexdigest()

        return ImageInfo(image_path, width, height, os.path.getsize(image_path), format, features, sha256)
    