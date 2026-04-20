Set up the OpenClaw Voice Chat app for me. Clone the repo from https://github.com/npv14/OpenClaw-VoiceChat into my .openclaw/voice-chat folder (or create the folder if it doesn't exist). Then create a config.json file in that folder with the following fields:

azure_speech_key — my Azure Cognitive Services speech subscription key
azure_speech_region — the Azure region (e.g. southeastasia)
gateway_url — the OpenClaw WebSocket gateway URL (default: ws://127.0.0.1:18789)
gateway_token — my OpenClaw auth token (from ~/.openclaw/token.txt)
stt_language — speech recognition language (e.g. vi-VN)
tts_voice — Azure TTS voice name (e.g. vi-VN-HoaiMyNeural)
session_key — OpenClaw session to send messages to (e.g. agent:main:main)
Then install the Python dependencies: pip install azure-cognitiveservices-speech websockets. Finally, run python app.py from the voice-chat folder to launch the app.

My Azure speech key is <YOUR_KEY>, region is <YOUR_REGION>.