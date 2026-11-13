"""Freeze a long-page layout diagnostic before observing comparison results.

These PDFs compile already source-checked public excerpts; they are neither
publisher-original PDFs nor independently human-annotated holdout data.
"""
import copy
import json
from hashlib import sha256
from pathlib import Path
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject,NameObject,DecodedStreamObject
from rag_app.processing import parse_pdf
from rag_app.evidence import make_revision,text_sha256,canonical_json
from .fixture import load_fixture,require


def main():
    root=Path(__file__).parent/'fixtures'
    source=load_fixture(root/'sqlite_technical_v1')
    out=root/'sqlite_longpage_v1';out.mkdir(exist_ok=False)
    docs=[];mapping={}
    for doc in source['manifest']['documents']:
        pages=json.loads((source['root']/doc['pages']).read_text())
        text='\n\n'.join(body for _,body in pages)
        offset=0
        for number,body in pages:
            mapping[(doc['source_id'],number)]=offset;offset+=len(body)+2
        writer=PdfWriter();page=writer.add_blank_page(width=900,height=2500)
        font=DictionaryObject({NameObject('/Type'):NameObject('/Font'),NameObject('/Subtype'):NameObject('/Type1'),NameObject('/BaseFont'):NameObject('/Helvetica')})
        page[NameObject('/Resources')]=DictionaryObject({NameObject('/Font'):DictionaryObject({NameObject('/F1'):writer._add_object(font)})})
        # Each original excerpt line occupies a real visible line on a tall page.
        commands=['BT /F1 10 Tf 40 2460 Td 13 TL']
        for i,line in enumerate(text.split('\n')):
            safe=line.replace('\\','\\\\').replace('(','\\(').replace(')','\\)')
            commands.append(('T* ' if i else '')+'('+safe+') Tj')
        commands.append('ET');stream=DecodedStreamObject();stream.set_data('\n'.join(commands).encode('ascii'))
        page[NameObject('/Contents')]=writer._add_object(stream)
        writer.add_metadata({'/Title':'Public SQLite excerpt compilation — AI diagnostic layout'})
        path=out/doc['pdf']
        with path.open('wb') as f:writer.write(f)
        parsed=parse_pdf(path)
        # pypdf removes some blank layout lines: derive a deterministic alignment
        # from original excerpt blocks, and require a unique occurrence per block.
        actual=parsed.pages[0][1]
        for number,body in pages:
            require(actual.count(body)==1,'Non-unique source excerpt in reflow')
            mapping[(doc['source_id'],number)]=actual.index(body)
        digest=sha256(path.read_bytes()).hexdigest();page_manifest=[[1,text_sha256(actual)]]
        revision=make_revision(doc['source_id'],digest,parsed.parser_spec,page_manifest)
        (out/doc['pages']).write_text(json.dumps(parsed.pages,ensure_ascii=False,indent=2))
        docs.append({**doc,'pdf_sha256':digest,'pages_sha256':sha256((out/doc['pages']).read_bytes()).hexdigest(),
                     'page_manifest':page_manifest,'revision_id':revision,
                     'parser_spec':parsed.parser_spec,'origin':'public source excerpt compilation; diagnostic reflow'})
    questions=copy.deepcopy(source['questions'])
    by_id={d['source_id']:d for d in docs}
    for q in questions:
        q.pop('relevant_chunk_uids')
        for group in q['required_groups']:
            for span in group['alternatives']:
                offset=mapping[(span['source_id'],span['page_number'])]
                span.update(start=span['start']+offset,end=span['end']+offset,page_number=1,
                            revision_id=by_id[span['source_id']]['revision_id'],page_sha256=by_id[span['source_id']]['page_manifest'][0][1])
                page=json.loads((out/by_id[span['source_id']]['pages']).read_text())[0][1]
                require(page[span['start']:span['end']]==span['quote'],'Reflow span mismatch')
        q['annotation_status']='ai_authored_source_checked_reflowed'
    (out/'questions.json').write_text(json.dumps(questions,ensure_ascii=False,indent=2))
    manifest={'schema_version':'sqlite-longpage-diagnostic/1','documents':docs,
              'original_manifest_sha256':sha256((source['root']/'manifest.json').read_bytes()).hexdigest(),
              'author':'OpenAI Codex (AI)','annotation_status':'ai_authored_source_checked_reflowed',
              'diagnostic_not_heldout':True,'planned_questions':16,
              'motivation':'same public facts on long pages expose boundary and same-page-selection failures',
              'files':{p.name:sha256(p.read_bytes()).hexdigest() for p in out.iterdir()}}
    (out/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2))
    configs=[{'name':'baseline','lexical':'legacy_unique','splitter':'fixed900/120','selection':'legacy_page'},
             {'name':'tf_only','lexical':'tf','splitter':'fixed900/120','selection':'legacy_page'},
             {'name':'technical_vs_tf','lexical':'tf_technical','splitter':'fixed900/120','selection':'legacy_page'},
             {'name':'splitter_only','lexical':'legacy_unique','splitter':'recursive256/0','selection':'legacy_page'},
             {'name':'selection_only','lexical':'legacy_unique','splitter':'fixed900/120','selection':'complementary'},
             {'name':'proposed_default','lexical':'tf','splitter':'fixed900/120','selection':'complementary'}]
    protocol={'version':1,'frozen_before_results':True,'datasets':['sqlite_technical_v1','sqlite_longpage_v1'],
              'configs':configs,'k':[5,30],'selected_k':5,'statistics':'whole active corpus',
              'causal_comparisons':{'tf_only':'baseline','technical_vs_tf':'tf_only','splitter_only':'baseline','selection_only':'baseline'},
              'combined_is_not_causal':'proposed_default','no_model_or_judge':True}
    (root.parent/'phase-two-protocol.json').write_text(json.dumps(protocol,indent=2))
    print(json.dumps({'fixture_sha256':sha256((out/'manifest.json').read_bytes()).hexdigest(),
                      'protocol_sha256':sha256((root.parent/'phase-two-protocol.json').read_bytes()).hexdigest()}))


if __name__=='__main__':main()
