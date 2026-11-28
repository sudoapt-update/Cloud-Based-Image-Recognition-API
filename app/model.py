"""Image classifier: MobileNetV2 (ImageNet, 1000 classes) running on ONNX Runtime."""

import numpy as np
import onnxruntime as ort
from PIL import Image, ImageOps

# ImageNet normalization constants (the model was trained with these)
MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)
INPUT_SIZE = 224


class ImageClassifier:
    def __init__(self, model_path: str, labels_path: str):
        self.session = ort.InferenceSession(model_path, providers=["CPUExecutionProvider"])
        self.input_name = self.session.get_inputs()[0].name
        self.labels = self._load_labels(labels_path)

    @staticmethod
    def _load_labels(path: str) -> list[str]:
        # synset.txt line format: "n01440764 tench, Tinca tinca" -> "tench"
        with open(path, encoding="utf-8") as f:
            return [line.split(" ", 1)[1].split(",")[0].strip() for line in f if line.strip()]

    @staticmethod
    def preprocess(image: Image.Image) -> np.ndarray:
        """Resize shorter side to 256, center-crop 224x224, normalize, HWC -> NCHW."""
        image = ImageOps.exif_transpose(image).convert("RGB")
        w, h = image.size
        scale = 256 / min(w, h)
        image = image.resize((round(w * scale), round(h * scale)), Image.Resampling.BILINEAR)
        left = (image.width - INPUT_SIZE) // 2
        top = (image.height - INPUT_SIZE) // 2
        image = image.crop((left, top, left + INPUT_SIZE, top + INPUT_SIZE))

        arr = np.asarray(image, dtype=np.float32) / 255.0
        arr = (arr - MEAN) / STD
        return arr.transpose(2, 0, 1)[np.newaxis].astype(np.float32)

    def predict(self, image: Image.Image, top_k: int = 5) -> list[dict]:
        logits = self.session.run(None, {self.input_name: self.preprocess(image)})[0][0]
        exp = np.exp(logits - logits.max())  # numerically stable softmax
        probs = exp / exp.sum()
        top = np.argsort(probs)[::-1][:top_k]
        return [{"label": self.labels[i], "confidence": round(float(probs[i]), 4)} for i in top]
