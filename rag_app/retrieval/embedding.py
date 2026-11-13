"""Explicit local BGE encoder; loading never downloads or selects a remote model."""
from dataclasses import dataclass, asdict
from hashlib import sha256
from pathlib import Path
import importlib.metadata
import json
from ..documents.evidence import canonical_json
from ..errors import ServiceError

BGE_REVISION = '7999e1d3359715c523056ef9478215996d62a620'
QUERY_PREFIX = '为这个句子生成表示以用于检索相关文章：'


@dataclass(frozen=True)
class EmbeddingSpec:
    model_id: str = 'BAAI/bge-small-zh-v1.5'
    revision: str = BGE_REVISION
    tokenizer_revision: str = BGE_REVISION
    pooling: str = 'cls'
    normalize: str = 'l2'
    dtype: str = 'float32'
    dimension: int = 512
    max_length: int = 512
    query_instruction: str = QUERY_PREFIX
    document_prefix: str = ''
    wrapper_lowercase: bool = False


def validate_vectors(values, count, dimension=512):
    import numpy as np
    if not isinstance(values, np.ndarray) or values.dtype != np.dtype('float32') or values.shape != (count, dimension):
        raise ServiceError(503, 'EMBEDDING_SHAPE', '向量数量、维度或数据类型不符合编码规范。')
    norms = np.linalg.norm(values, axis=1)
    if not np.isfinite(values).all() or not np.isfinite(norms).all() or (norms <= 0).any():
        raise ServiceError(503, 'EMBEDDING_VALUES', '向量包含非有限值或零向量。')
    if not np.allclose(norms, 1.0, atol=2e-5):
        raise ServiceError(503, 'EMBEDDING_NORMALIZATION', '向量未按约定归一化。')
    return values


class BGEEmbedder:
    def __init__(self, model_dir: Path, *, spec=None, batch_size=8, threads=2):
        if type(batch_size) is not int or not 1 <= batch_size <= 32:
            raise ValueError('batch_size must be 1..32')
        self.spec = spec or EmbeddingSpec()
        # 这些字段共同定义固定 BGE 编码约定，不能只按模型名称判断兼容。
        expected_contract = {
            'model_id': 'BAAI/bge-small-zh-v1.5',
            'revision': BGE_REVISION,
            'tokenizer_revision': BGE_REVISION,
            'pooling': 'cls',
            'normalize': 'l2',
            'dtype': 'float32',
            'dimension': 512,
            'max_length': 512,
            'document_prefix': '',
        }
        actual_contract = {
            'model_id': self.spec.model_id,
            'revision': self.spec.revision,
            'tokenizer_revision': self.spec.tokenizer_revision,
            'pooling': self.spec.pooling,
            'normalize': self.spec.normalize,
            'dtype': self.spec.dtype,
            'dimension': self.spec.dimension,
            'max_length': self.spec.max_length,
            'document_prefix': self.spec.document_prefix,
        }
        if actual_contract != expected_contract:
            raise ValueError('Unsupported BGE encoding contract')

        # 清单结构与版本检查先于文件读取和模型加载。
        model_dir = Path(model_dir)
        try:
            manifest = json.loads((model_dir/'local-model-manifest.json').read_text())
            revision, files = manifest['revision'], manifest['files']
            required={'config.json','modules.json','1_Pooling/config.json','model.safetensors','tokenizer.json','tokenizer_config.json','vocab.txt','special_tokens_map.json','sentence_bert_config.json','config_sentence_transformers.json'}
            if not isinstance(revision, str) or not revision or not isinstance(files, dict) or not required.issubset(files):
                raise ValueError('Incomplete local model manifest')
        except (OSError,ValueError,KeyError,TypeError) as error:
            raise ServiceError(503,'MODEL_MANIFEST_INVALID','Local model manifest is missing or incomplete') from error
        if revision != self.spec.revision:
            raise ServiceError(503, 'MODEL_REVISION_MISMATCH', '本地模型版本不符。')
        # 加载前核对文件，避免被替换的权重仍沿用旧内容指纹。
        for name, digest in files.items():
            path = model_dir/name
            if Path(name).is_absolute() or '..' in Path(name).parts or path.is_symlink() or sha256(path.read_bytes()).hexdigest() != digest:
                raise ServiceError(503, 'MODEL_FILE_MISMATCH', '本地模型文件校验失败。')

        # 仅加载已校验的本地模型；加载顺序及参数保持固定。
        import torch
        from sentence_transformers import SentenceTransformer
        torch.set_num_threads(threads)
        self.model = SentenceTransformer(str(model_dir), device='cpu', local_files_only=True, trust_remote_code=False,
                                         model_kwargs={'use_safetensors': True})
        self.model.eval()
        self.model.max_seq_length = 512

        # 封装行为与指纹共同定义查询和文档编码的身份。
        # The upstream ST wrapper defaults to lowercasing even though this
        # model's tokenizer does not. Match the frozen Transformers reference.
        if self.spec.wrapper_lowercase is not False:
            raise ValueError('Wrapper lowercasing is not the reference encoding contract')
        self.model[0].do_lower_case = False
        self.model.prompts = {}
        self.model.default_prompt_name = None
        pooling = self.model[1]
        if not pooling.pooling_mode_cls_token or any(getattr(pooling, 'pooling_mode_'+name, False) for name in ('mean_tokens','max_tokens','mean_sqrt_len_tokens','weightedmean_tokens','lasttoken')):
            raise ServiceError(503, 'MODEL_POOLING_MISMATCH', '本地封装的池化与 CLS 规范不一致。')
        self.batch_size = batch_size
        self.contract = {**asdict(self.spec), 'dependencies': {n: importlib.metadata.version(n) for n in ('torch','transformers','sentence-transformers','tokenizers','numpy')},
                         'files_sha256': files}
        self.fingerprint = sha256(canonical_json(self.contract).encode()).hexdigest()
        self.calls = 0

    def complete_input(self, text, role):
        if role not in ('document','query') or not isinstance(text,str) or not text.strip():
            raise ValueError('Nonempty text and explicit embedding role required')
        return (self.spec.query_instruction if role == 'query' else self.spec.document_prefix) + text

    def token_count(self, text):
        # prepare 传入已加角色前缀的完整输入；这里计入模型特殊 token。
        return len(self.model.tokenizer(text, add_special_tokens=True, truncation=False)['input_ids'])

    def prepare(self, texts, role):
        inputs = [self.complete_input(t, role) for t in texts]
        counts = [self.token_count(t) for t in inputs]
        if any(n > self.spec.max_length for n in counts):
            raise ServiceError(422, 'EMBEDDING_INPUT_TOO_LONG', '完整模型输入超过512 token；请显式选择另一切分配置，不能静默截断。')
        return inputs, counts

    def encode(self, texts, role):
        import numpy as np
        inputs, counts = self.prepare(texts, role)
        if not inputs:
            return np.empty((0,512), dtype=np.float32), counts
        vectors = []
        for offset in range(0,len(inputs),self.batch_size):
            batch = inputs[offset:offset+self.batch_size]
            try:
                result = self.model.encode(batch, batch_size=self.batch_size, prompt='', convert_to_numpy=True,
                                           normalize_embeddings=True, show_progress_bar=False, precision='float32')
            except (RuntimeError,MemoryError) as error:
                raise ServiceError(503,'EMBEDDING_EXECUTION_FAILED','Local embedding execution failed; no automatic retry') from error
            vectors.append(validate_vectors(result,len(batch)))
            self.calls += 1
        return np.concatenate(vectors,axis=0), counts
