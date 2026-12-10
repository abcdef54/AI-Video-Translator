from faster_whisper import download_model

print("Downloading 'large-v3' model to ./models/large-v3 ...")

# This downloads the model files to a folder named 'models' inside your project
model_path = download_model("large-v3", output_dir="./models/large-v3")

print(f"Model downloaded successfully to: {model_path}")
print("You can now run backend/main.py!")
