import argparse
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--input', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--model', default='small')
    args = parser.parse_args()

    try:
        from faster_whisper import WhisperModel
    except ImportError as error:
        raise SystemExit('缺少 faster-whisper。请按 docs/game-media-pipeline.md 安装媒体依赖。') from error

    model = WhisperModel(args.model, device='cpu', compute_type='int8')
    segments, info = model.transcribe(args.input, beam_size=5, vad_filter=True)
    rows = [
        {'start': round(segment.start, 3), 'end': round(segment.end, 3), 'text': segment.text.strip()}
        for segment in segments
        if segment.text.strip()
    ]
    output = {
        'model': args.model,
        'language': info.language,
        'languageProbability': round(info.language_probability, 4),
        'segments': rows,
    }
    Path(args.output).write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f"ASR完成：{len(rows)}条，语言={info.language}，概率={info.language_probability:.3f}")


if __name__ == '__main__':
    main()
