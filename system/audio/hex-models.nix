# Hash-pinned offline speech-to-text and VAD weights for Hex 3.9.x.
{ fetchurl }:
{
  parakeet = fetchurl {
    url = "https://huggingface.co/handy-computer/parakeet-tdt-0.6b-v3-gguf/resolve/85ac09ea12fc4b1112fa76810059364bc6adc9de/parakeet-tdt-0.6b-v3-Q8_0.gguf";
    sha256 = "5859f77944efcd8eafa23a6350731960b2b55b2203df51f319665c807d802cc7";
  };
  vad = fetchurl {
    url = "https://huggingface.co/handy-computer/silero-vad-v6.2-gguf/resolve/a9b2d61c20ae4ddf3644edb34969e8185a485448/silero-vad-v6.2-F32.gguf";
    sha256 = "0d871a800c420fdd5d1b17a3aea4296d1c39608f0ff4a9295eb76457eb1c88e6";
  };
}
