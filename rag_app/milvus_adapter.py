"""Teaching comparison adapter, explicitly opened by the isolated Milvus runner.

It consumes the same verified exact artifact; it is not a default Store backend.
All filtered hits are requested before stable tie ordering (small-corpus adapter).
"""
import json
from pathlib import Path
from .retrieval.embedding import validate_vectors
from .documents.evidence import canonical_json
from .errors import ServiceError


class MilvusAdapter:
    def __init__(self,path,generation,spec_fingerprint):
        from pymilvus import MilvusClient
        self.path=Path(path);self.generation=generation;self.spec=spec_fingerprint
        self.meta=self.path.with_suffix('.manifest.json')
        if self.path.is_symlink() or self.meta.is_symlink():raise ValueError('Symlinked Milvus artifact')
        if self.meta.exists():
            saved=json.loads(self.meta.read_text())
            if saved!={'generation_id':generation,'embedding_spec_sha256':spec_fingerprint}:
                raise ServiceError(409,'VECTOR_GENERATION_MISMATCH','Milvus generation/spec mismatch')
        elif self.path.exists():
            raise ServiceError(503,'VECTOR_MANIFEST_INVALID','Existing Milvus database has no manifest')
        self.client=MilvusClient(uri=str(self.path))
    def close(self):
        from milvus_lite.server_manager import server_manager_instance
        try:self.client.close()
        finally:server_manager_instance.release_server(str(self.path))
    def build(self,ids,matrix):
        from pymilvus import DataType
        validate_vectors(matrix,len(ids))
        if self.client.has_collection('chunks'):raise ValueError('Milvus artifact already built; reopen or use a fresh path')
        schema=self.client.create_schema(auto_id=False,enable_dynamic_field=False)
        schema.add_field('id',DataType.INT64,is_primary=True)
        schema.add_field('document_id',DataType.VARCHAR,max_length=64)
        schema.add_field('generation_id',DataType.VARCHAR,max_length=32)
        schema.add_field('vector',DataType.FLOAT_VECTOR,dim=512)
        params=self.client.prepare_index_params();params.add_index('vector',index_type='FLAT',metric_type='IP')
        self.client.create_collection('chunks',schema=schema,index_params=params,consistency_level='Strong')
        for start in range(0,len(ids),128):
            rows=[{'id':int(r['chunk_id']),'document_id':r['document_id'],'generation_id':self.generation,'vector':matrix[i].tolist()} for i,r in enumerate(ids[start:start+128],start)]
            self.client.insert('chunks',rows)
        self.client.flush('chunks')
        self.meta.write_text(canonical_json({'generation_id':self.generation,'embedding_spec_sha256':self.spec}))
    def search(self,query,allowed_documents,limit=30):
        validate_vectors(query,1)
        if not allowed_documents:return []
        scope='generation_id == '+json.dumps(self.generation)+' and document_id in '+json.dumps(sorted(allowed_documents))
        count=self.client.query('chunks',filter=scope,output_fields=['count(*)'])[0]['count(*)']
        if not count:return []
        if count>16384:raise ServiceError(422,'MILVUS_COMPARISON_LIMIT','Teaching adapter supports at most 16384 filtered rows')
        hits=self.client.search('chunks',data=query.tolist(),filter=scope,limit=count,search_params={'metric_type':'IP','params':{}},output_fields=['document_id'])[0]
        return sorted([(int(h['id']),float(h['distance'])) for h in hits],key=lambda h:(-h[1],h[0]))[:limit]
    def delete(self,document_id):
        self.client.delete('chunks',filter='document_id == '+json.dumps(document_id))
        self.client.flush('chunks')

