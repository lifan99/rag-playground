"""Optional ADR02 candidate; imports heavy dependencies only when requested."""
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from ..config import COORDINATES
from ..errors import ServiceError

TOKENIZER_SHA256='48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26'
SEPARATORS=['\n\n','\n','。','！','？','；','，',' ','']


def candidate_spec(size=256, *, revision=2):
    if type(revision) is not int or revision not in (1, 2):
        raise ValueError('Unsupported splitter revision')
    return {'algorithm':f'recursive-page-token/{revision}','size':size,'overlap':0,
            'library':'langchain-text-splitters','version':'1.1.3',
            'tokenizers_version':'0.22.2','tokenizer_sha256':TOKENIZER_SHA256,
            'tokenizer_revision':'7999e1d3359715c523056ef9478215996d62a620',
            'add_special_tokens':False,'strip_whitespace':False,'keep_separator':True,
            'separators':SEPARATORS,'coordinates':COORDINATES}


def local_token_splitter(model_dir=None):
    """Use the verified local BGE installation when available, with the same pinned digest."""
    tokenizer = (Path(model_dir) / 'tokenizer.json' if model_dir is not None else
                 Path(__file__).resolve().parents[2] / 'evaluation/assets/bge-tokenizer.json')
    try:
        return RecursivePageSplitter(tokenizer)
    except ValueError as exc:
        raise ServiceError(503, 'SPLITTER_TOKENIZER_INVALID', '本地分词器与要求的 BGE 版本不符。') from exc


class RecursivePageSplitter:
    def __init__(self, tokenizer_path: Path, size=256):
        if type(size) is not int or size<1:
            raise ValueError('Token size must be a positive integer')
        try:
            from langchain_text_splitters import RecursiveCharacterTextSplitter
            from tokenizers import Tokenizer
        except ImportError:
            raise ServiceError(503,'SPLITTER_UNAVAILABLE','候选切分器依赖未安装；活动索引保持不变。') from None
        if version('langchain-text-splitters')!='1.1.3' or version('tokenizers')!='0.22.2':
            raise ServiceError(503,'SPLITTER_VERSION_MISMATCH','候选切分器版本不符。')
        try:
            data=Path(tokenizer_path).read_bytes()
        except OSError as exc:
            raise ServiceError(503, 'SPLITTER_TOKENIZER_UNAVAILABLE', '无法读取本地 BGE 分词器。请检查分词器文件。') from exc
        if sha256(data).hexdigest()!=TOKENIZER_SHA256:
            raise ValueError('Tokenizer hash mismatch')
        self.tokenizer=Tokenizer.from_str(data.decode())
        self.tokenizer.no_truncation();self.tokenizer.no_padding()
        self.spec=candidate_spec(size)
        self.splitter=RecursiveCharacterTextSplitter(separators=SEPARATORS,
            chunk_size=size,chunk_overlap=0,length_function=self._split_cost,
            keep_separator=True,strip_whitespace=False)

    def _split_cost(self, text):
        # The merge loop must evict trailing whitespace as well as text at
        # overlap=0. A zero-cost nonempty fragment would be emitted twice.
        return max(1, self.length(text)) if text else 0

    def length(self,text):
        # 切分预算只计正文 token；编码器另行检查含角色前缀和特殊 token 的完整输入。
        return len(self.tokenizer.encode(text,add_special_tokens=False).ids)

    def split(self,text):
        # Zero overlap and retained separators give an exact partition. This is
        # deliberate: offsets follow a cursor, never ambiguous string.find.
        cursor=0
        for piece in self.splitter.split_text(text):
            end=cursor+len(piece)
            if text[cursor:end]!=piece or self.length(piece)>self.spec['size']:
                raise ValueError('Splitter failed exact partition or token budget')
            if piece.strip():
                yield cursor,end,piece
            # 空白片段不产出检索块，但仍推进来源游标，保留后续字符偏移。
            cursor=end
        if cursor!=len(text):
            raise ValueError('Splitter failed to preserve complete page')
