import torch
from PIL import Image
from transformers import AutoProcessor, AutoModel
import hashlib
import os
from pillow_heif import register_heif_opener
import pillow_jxl
from rapidocr import RapidOCR, EngineType

register_heif_opener()

MODEL_ID = "google/siglip2-base-patch16-224"

def embedding2bytes(embedding):
    return embedding.detach().cpu().numpy().astype("float32").tobytes()

class ImageInfo():
    """
    path, width, height, file_size, embedding, format, sha256, raw_text, text_embedding
    """
    def __init__(self, path, width, height, file_size, format, image_embedding, sha256, raw_text, text_embedding):
        self.path = path
        self.width = width
        self.height = height
        self.format = format
        self.file_size = file_size
        self.sha256 = sha256
        self.image_embedding = image_embedding

        self.raw_text = raw_text
        self.text_embedding = text_embedding


    def as_tuple(self, doEmbedding2bytes=True) -> tuple:
        if doEmbedding2bytes:
            return (self.path.lower(), self.width, self.height, self.file_size, self.format, embedding2bytes(self.image_embedding), self.sha256, self.raw_text, embedding2bytes(self.text_embedding))
        else:
            return (self.path, self.width, self.height, self.file_size, self.format, self.image_embedding, self.sha256, self.raw_text, self.text_embedding)



class ImageIndexer():
    def __init__(self):
        self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        print(f"Using device: {self.device}")

        self.processor = AutoProcessor.from_pretrained(
            MODEL_ID,
            local_files_only=True
        )
        
        print("Loading image model")
        self.model = AutoModel.from_pretrained(
            MODEL_ID,
            local_files_only=True
        ).to(self.device)
        
        self.model.eval()
        print("Loading text model")
        self.ocr = RapidOCR(
            params={
                "Det.engine_type": EngineType.TORCH,
                "Cls.engine_type": EngineType.TORCH,
                "Rec.engine_type": EngineType.TORCH,

                "EngineConfig.torch.use_cuda": True,
                "EngineConfig.torch.cuda_ep_cfg.device_id": 0,
            }
        )


    def get_sha256(self, image_path: str) -> str | None:
        try:
            with open(image_path, "rb") as file:
                return hashlib.file_digest(file, "sha256").hexdigest()
        except FileNotFoundError:
            return None

    
    def extract_text(self, image_path: str) -> str | None:
        try:
            results = self.ocr(image_path)

            if results.txts is None:
                return ""

            return " ".join(results.txts)
        except Exception:
            return None



    def get_text_embedding(self, text: str):
        inputs = self.processor(
            text=[text.lower()],   # SigLIP2 was trained on lowercased text
            padding="max_length",
            truncation=True,
            max_length=64,
            return_tensors="pt"
        ).to(self.device)

        with torch.inference_mode():
            features = self.model.get_text_features(**inputs)

            if not isinstance(features, torch.Tensor):
                features = features.pooler_output

            features = torch.nn.functional.normalize(
                features, dim=-1
            )

        return features
    

    def index_image(self, image_path: str) -> ImageInfo | None:
        # TODO: First check path against database to ensure no duplicates, by checking path and sha256

        # Load an image
        try:
            image = Image.open(image_path)
        except Exception as e:
            print(f"Could not decode {image_path}: {type(e).__name__}: {e}")
            return None
        width, height = image.size
        img_format = image.format
        image = image.convert("RGB")
    
        inputs = self.processor(
            images=image,
            return_tensors="pt"
        ).to(self.device)
        
        image.close()

        # Generate image embedding
        with torch.inference_mode():
            img_features = self.model.get_image_features(**inputs)
            # Handle Transformers versions returning a model output
            if not isinstance(img_features, torch.Tensor):
                img_features = img_features.pooler_output
            # normalize I think
            img_features = torch.nn.functional.normalize(img_features, dim=-1)

        
        raw_text = self.extract_text(image_path)
        if raw_text is None:
            raw_text = ""
        
        text_embedding = self.get_text_embedding(raw_text)

        return ImageInfo(image_path, width, height, os.path.getsize(image_path), img_format, img_features, self.get_sha256(image_path), raw_text, text_embedding)