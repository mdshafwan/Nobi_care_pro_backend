import os
import numpy as np
import pandas as pd
import joblib
from typing import List, Dict, Any, Tuple
from tensorflow.keras.models import load_model
from app.core.config import settings

# Critical red flag symptoms triggering high acuity
CRITICAL_SYMPTOMS = {
    "chest_pain", "breathlessness", "coma", "stomach_bleeding",
    "altered_sensorium", "acute_liver_failure", "weakness_of_one_body_side",
    "slurred_speech", "high_fever", "dehydration", "fast_heart_rate",
    "loss_of_balance", "unsteadiness", "swelling_joints"
}

DISEASE_METADATA_MAP: Dict[str, Tuple[str, str, str, str]] = {
    "Heart attack": ("ESI-1", "Resuscitation", "Critical", "Cardiology"),
    "Paralysis (brain hemorrhage)": ("ESI-1", "Resuscitation", "Critical", "Neurology"),
    "Pneumonia": ("ESI-2", "Emergent", "Urgent", "Pulmonology"),
    "Bronchial Asthma": ("ESI-2", "Emergent", "Urgent", "Pulmonology"),
    "Dengue": ("ESI-2", "Emergent", "Urgent", "Internal Medicine"),
    "Typhoid": ("ESI-3", "Urgent", "Urgent", "Internal Medicine"),
    "Malaria": ("ESI-2", "Emergent", "Urgent", "Internal Medicine"),
    "Tuberculosis": ("ESI-2", "Emergent", "Urgent", "Pulmonology"),
    "Hypoglycemia": ("ESI-2", "Emergent", "Urgent", "Endocrinology"),
    "Hepatitis A": ("ESI-3", "Urgent", "Routine", "Gastroenterology"),
    "Hepatitis B": ("ESI-3", "Urgent", "Routine", "Gastroenterology"),
    "Hepatitis C": ("ESI-3", "Urgent", "Routine", "Gastroenterology"),
    "Hepatitis D": ("ESI-3", "Urgent", "Routine", "Gastroenterology"),
    "Hepatitis E": ("ESI-3", "Urgent", "Routine", "Gastroenterology"),
    "Alcoholic hepatitis": ("ESI-3", "Urgent", "Urgent", "Gastroenterology"),
    "Jaundice": ("ESI-3", "Urgent", "Routine", "Gastroenterology"),
    "Peptic ulcer diseae": ("ESI-3", "Urgent", "Routine", "Gastroenterology"),
    "GERD": ("ESI-3", "Urgent", "Routine", "Gastroenterology"),
    "Gastroenteritis": ("ESI-3", "Urgent", "Routine", "Gastroenterology"),
    "Chronic cholestasis": ("ESI-3", "Urgent", "Routine", "Gastroenterology"),
    "Diabetes ": ("ESI-3", "Urgent", "Routine", "Endocrinology"),
    "Hypertension ": ("ESI-3", "Urgent", "Routine", "Cardiology"),
    "Migraine": ("ESI-4", "Less Urgent", "Routine", "Neurology"),
    "Cervical spondylosis": ("ESI-4", "Less Urgent", "Routine", "Orthopedics"),
    "Osteoarthristis": ("ESI-4", "Less Urgent", "Routine", "Orthopedics"),
    "Arthritis": ("ESI-4", "Less Urgent", "Routine", "Orthopedics"),
    "Fungal infection": ("ESI-5", "Non-Urgent", "Routine", "Dermatology"),
    "Allergy": ("ESI-4", "Less Urgent", "Routine", "Internal Medicine"),
    "Drug Reaction": ("ESI-2", "Emergent", "Urgent", "Internal Medicine"),
    "Acne": ("ESI-5", "Non-Urgent", "Routine", "Dermatology"),
    "Psoriasis": ("ESI-5", "Non-Urgent", "Routine", "Dermatology"),
    "Impetigo": ("ESI-4", "Less Urgent", "Routine", "Dermatology"),
    "Urinary tract infection": ("ESI-3", "Urgent", "Routine", "Urology"),
}


class DiseasePredictionService:
    def __init__(self):
        self.model = None
        self.encoder = None
        self.feature_columns: List[str] = []
        self._load_artifacts()

    def _find_file(self, *possible_paths) -> str:
        for p in possible_paths:
            if p and os.path.exists(p):
                return p
        return ""

    def _load_artifacts(self):
        try:
            # Check ml_artifacts folder, root folder, and config path
            model_path = self._find_file(
                "ml_artifacts/disease_prediction_model.keras",
                "disease_prediction_model.keras",
                settings.MODEL_PATH,
            )
            encoder_path = self._find_file(
                "ml_artifacts/label_encoder.joblib",
                "label_encoder.joblib",
                settings.ENCODER_PATH,
            )
            csv_path = self._find_file(
                "ml_artifacts/Training.csv",
                "Training.csv",
                settings.TRAINING_CSV_PATH,
            )

            if model_path:
                self.model = load_model(model_path)
                print(f"✅ [ML Service] Model loaded successfully from {model_path}")
            else:
                print("⚠️ [ML Service Warning] disease_prediction_model.keras not found in root or ml_artifacts/")

            if encoder_path:
                self.encoder = joblib.load(encoder_path)
                print(f"✅ [ML Service] Label encoder loaded successfully from {encoder_path}")
            else:
                print("⚠️ [ML Service Warning] label_encoder.joblib not found in root or ml_artifacts/")

            if csv_path:
                df = pd.read_csv(csv_path)
                if "prognosis" in df.columns:
                    self.feature_columns = list(df.drop("prognosis", axis=1).columns)
                else:
                    self.feature_columns = list(df.columns)
                print(f"✅ [ML Service] Feature columns loaded ({len(self.feature_columns)} indicators)")
            else:
                print("⚠️ [ML Service Warning] Training.csv not found in root or ml_artifacts/")
        except Exception as e:
            print(f"❌ [ML Service Error] Artifact loading error: {e}")

    def predict_legacy(self, symptoms: List[str]) -> Dict[str, Any]:
        if not self.model or not self.encoder or not self.feature_columns:
            return {"disease": "Model Not Loaded", "confidence": 0.0}

        input_vector = np.zeros(len(self.feature_columns))
        normalized = [s.strip().lower().replace(" ", "_") for s in symptoms]

        for s in normalized:
            if s in self.feature_columns:
                idx = self.feature_columns.index(s)
                input_vector[idx] = 1

        prediction = self.model.predict(np.array([input_vector]), verbose=0)
        predicted_class = int(np.argmax(prediction[0]))
        disease = self.encoder.inverse_transform([predicted_class])[0]
        confidence = float(np.max(prediction[0]))

        return {"disease": disease, "confidence": confidence}

    def predict_differential(self, symptoms: List[str]) -> Dict[str, Any]:
        if not self.model or not self.encoder or not self.feature_columns:
            return {
                "disease": "System Initializing",
                "confidence": 0.0,
                "topDifferentials": [],
                "esiLevel": "ESI-4",
                "esiLabel": "Less Urgent",
                "urgency": "Routine",
                "isCritical": False,
                "recommendedDepartment": "Internal Medicine",
                "summaryNote": "AI Differential analysis currently initializing."
            }

        input_vector = np.zeros(len(self.feature_columns))
        has_critical_symptom = False

        for s in symptoms:
            clean_s = s.strip().lower().replace(" ", "_")
            if clean_s in CRITICAL_SYMPTOMS:
                has_critical_symptom = True
            if clean_s in self.feature_columns:
                idx = self.feature_columns.index(clean_s)
                input_vector[idx] = 1

        prediction = self.model.predict(np.array([input_vector]), verbose=0)[0]
        top_indices = np.argsort(prediction)[::-1][:3]
        top_differentials = []

        for idx in top_indices:
            cond_name = self.encoder.inverse_transform([idx])[0]
            score = float(prediction[idx])
            top_differentials.append({
                "disease": cond_name,
                "confidence": round(score, 4),
                "concordancePercent": round(score * 100, 1),
            })

        primary_disease = top_differentials[0]["disease"]
        primary_confidence = top_differentials[0]["confidence"]

        meta = DISEASE_METADATA_MAP.get(
            primary_disease, ("ESI-3", "Urgent", "Routine", "Internal Medicine")
        )
        esi_level, esi_label, urgency, dept = meta

        is_critical = has_critical_symptom or esi_level in ["ESI-1", "ESI-2"]
        if has_critical_symptom and esi_level not in ["ESI-1", "ESI-2"]:
            esi_level = "ESI-2"
            esi_label = "Emergent"
            urgency = "Urgent"

        concordance = round(primary_confidence * 100, 1)
        summary_note = (
            f"AI Differential: {primary_disease} ({concordance}% concordance, {esi_level}) — "
            f"Recommended Department: {dept}"
        )

        return {
            "disease": primary_disease,
            "confidence": primary_confidence,
            "topDifferentials": top_differentials,
            "esiLevel": esi_level,
            "esiLabel": esi_label,
            "urgency": urgency,
            "isCritical": is_critical,
            "recommendedDepartment": dept,
            "summaryNote": summary_note,
        }


ml_service = DiseasePredictionService()