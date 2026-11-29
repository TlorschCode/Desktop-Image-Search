import torch
from PIL import Image
from transformers import AutoProcessor, AutoModel

MODEL_ID = "google/siglip2-base-patch16-224"

print("Beginning...")

# Select GPU if available
device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

print(f"Using device: {device}")

print("Loading processor...")
processor = AutoProcessor.from_pretrained(
    MODEL_ID,
    local_files_only=True
)

print("Loading model...")
model = AutoModel.from_pretrained(
    MODEL_ID,
    local_files_only=True
).to(device)

model.eval()

print("Model loaded successfully!")

def index_text(text: str):
    inputs = processor(
        text=[text],
        padding="max_length",
        truncation=True,
        max_length=64,
        return_tensors="pt"
    ).to(device)

    with torch.inference_mode():
        features = model.get_text_features(**inputs)

        if not isinstance(features, torch.Tensor):
            features = features.pooler_output

        features = torch.nn.functional.normalize(
            features, dim=-1
        )

    return features

def index_image(image_path: str):
    # Load an image
    image = Image.open(image_path).convert("RGB")

    inputs = processor(
        images=image,
        return_tensors="pt"
    ).to(device)

    # Generate image embedding
    with torch.inference_mode():
        features = model.get_image_features(**inputs)
        # Handle Transformers versions returning a model output
        if not isinstance(features, torch.Tensor):
            features = features.pooler_output
        # normalize I think
        features = torch.nn.functional.normalize(features, dim=-1)

    print("Image embedding generated!")
    return features


queries = [
    "a photo of a dog",
    "a photograph of a golden retriever",
    "a picture of an animal",
    "a photograph of a car",
    "a person holding a smartphone"
]

image_features = index_image("./doggo.jpg")

for query in queries:
    text_features = index_text(query)

    similarity = (text_features @ image_features.T).item()

    print(f"{similarity:.4f} | {query}")

with torch.inference_mode():
    outputs = model(**processor(
        images=Image.open("./doggo.jpg").convert("RGB"),
        text=["a photo of a dog"],
        padding="max_length",
        return_tensors="pt"
    ).to(device))

    logits = outputs.logits_per_image
    probability = torch.sigmoid(logits).item()

print(f"SigLIP2 score: {probability:.2%}")