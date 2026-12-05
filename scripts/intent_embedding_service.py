"""CPU-only BGE service for intent prototypes and user-query embeddings."""
import argparse
import os

import torch
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from transformers import AutoModel, AutoTokenizer
import uvicorn


class EmbeddingRequest(BaseModel):
    model: str
    input: list[str] = Field(min_length=1, max_length=32)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--model', required=True)
    parser.add_argument('--port', type=int, default=18881)
    args = parser.parse_args()
    torch.set_num_threads(2)
    tokenizer = AutoTokenizer.from_pretrained(args.model, local_files_only=True)
    encoder = AutoModel.from_pretrained(args.model, local_files_only=True).eval().to('cpu')
    app = FastAPI()

    @app.get('/health')
    def health():
        return {'status': 'ready', 'device': 'cpu', 'model': 'bge-small-zh-v1.5','pid':os.getpid()}

    @app.post('/v1/embeddings')
    def embeddings(request: EmbeddingRequest):
        if request.model != 'bge-small-zh-v1.5':
            raise HTTPException(400, 'Unknown embedding model')
        tokens = tokenizer(request.input, padding=True, truncation=True, max_length=512, return_tensors='pt')
        with torch.inference_mode():
            vectors = torch.nn.functional.normalize(encoder(**tokens).last_hidden_state[:, 0], p=2, dim=1)
        return {'model': request.model, 'data': [
            {'index': i, 'embedding': vector} for i, vector in enumerate(vectors.tolist())]}

    uvicorn.run(app, host='127.0.0.1', port=args.port, log_level='warning')


if __name__ == '__main__':
    main()
