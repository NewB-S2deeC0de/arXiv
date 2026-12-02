"""Bounded Parquet decoding and disk-backed structural metrics."""
from collections import Counter, deque
import math
from pathlib import Path
import sqlite3
import pyarrow.parquet as pq
from .common import KINDS, SCHEMAS, ReportError, need, number


def distribution(values):
    """Exact frequency histogram + linear (Hyndman/Fan type 7) quantiles."""
    counts = Counter(values)
    return histogram(counts)


def histogram(counts):
    counts = {k: int(v) for k,v in counts.items() if v}
    n = sum(counts.values()); pairs = sorted(counts.items())
    def at(index):
        cursor = 0
        for value, count in pairs:
            cursor += count
            if index < cursor: return value
        raise ReportError('quantile_index')
    def q(p):
        if not n: return None
        position = (n-1)*p; lower = math.floor(position); upper = math.ceil(position)
        return at(lower)+(at(upper)-at(lower))*(position-lower)
    return {'n': n, 'sum': sum(v*c for v,c in pairs), 'mean': sum(v*c for v,c in pairs)/n if n else None,
            'histogram': [[v,c] for v,c in pairs], 'quantile_method': 'linear_type7',
            'quantiles': {str(p): q(p) for p in (0,.25,.5,.75,.95,1)}}


def combine_histograms(items):
    c = Counter()
    for item in items:
        c.update({v:n for v,n in item['histogram']})
    return histogram(c)


def scan_tables(root, coverage, db_path, *, batch_size=4096, batch_bytes=64*1024**2,
                graph_nodes=200_000, sqlite_bytes=8*1024**3, row_group_bytes=256*1024**2):
    """Read every column to decode pages; only aggregate/ID data enters SQLite.

    No content is persisted. A giant single graph fails explicitly at its budget.
    SQLite holds all global joins/uniqueness; Python graph state is per version.
    """
    root = Path(root); counts = {}; fields = Counter(); types = Counter()
    db = sqlite3.connect(db_path)
    db.executescript('''PRAGMA journal_mode=OFF; PRAGMA temp_store=FILE; PRAGMA cache_size=-8192;
    CREATE TABLE coverage(pub TEXT PRIMARY KEY, parsed INTEGER, elems INTEGER, bibs INTEGER, before_nodes INTEGER);
    CREATE TABLE elements(id TEXT PRIMARY KEY, pub TEXT, kind TEXT);
    CREATE INDEX elements_pub ON elements(pub);
    CREATE INDEX elements_kind_pub ON elements(kind,pub);
    CREATE TABLE edges(pub TEXT, version INTEGER, child TEXT, parent TEXT, PRIMARY KEY(pub,version,child,parent));
    CREATE INDEX edges_child ON edges(pub,version,child);
    CREATE INDEX edges_child_global ON edges(child);
    CREATE TABLE bibs(pub TEXT, key TEXT, PRIMARY KEY(pub,key));''')
    db.executemany('INSERT INTO coverage VALUES (?,?,?,?,?)',[(k,v['versions_parsed'],v['elements_after'],v['bibtex_after'],v['elements_before']) for k,v in coverage.items()])
    try:
        for name,schema in SCHEMAS.items():
            file = pq.ParquetFile(root/f'{name}.parquet')
            need(file.schema_arrow.equals(schema, check_metadata=False), 'parquet_schema_mismatch_'+name)
            need(all(file.metadata.row_group(i).total_byte_size<=row_group_bytes for i in range(file.metadata.num_row_groups)), 'row_group_decode_budget_exceeded')
            decoded = 0
            for batch in file.iter_batches(batch_size=batch_size):
                need(batch.nbytes <= batch_bytes, 'decoded_batch_budget_exceeded')
                for field in schema:
                    if not field.nullable: need(batch.column(field.name).null_count == 0, 'null_required_column')
                # Decode all columns above; project before converting IDs, never content.
                selected = ['element_id','arxiv_id','kind'] if name=='elements' else schema.names
                rows = batch.select(selected).to_pylist()
                for row in rows:
                    paper = row['arxiv_id']; need(paper in coverage, 'table_publication_outside_coverage')
                    if name=='elements':
                        need(row['kind'] in KINDS, 'invalid_element_kind')
                        need(row['element_id'].startswith(paper.replace('.','-').replace('/','-')+'#'), 'element_prefix_mismatch')
                        db.execute('INSERT INTO elements VALUES (?,?,?)',(row['element_id'],paper,row['kind']))
                    elif name=='hierarchy':
                        number(row['version'],integer=True); need(row['version']>0,'nonpositive_version')
                        need(row['element_id']!=row['parent_id'], 'self_edge')
                        db.execute('INSERT INTO edges VALUES (?,?,?,?)',(paper,row['version'],row['element_id'],row['parent_id']))
                    else:
                        need(isinstance(row['citation_key'],str) and row['citation_key'].strip(), 'blank_citation_key')
                        db.execute('INSERT INTO bibs VALUES (?,?)',(paper,row['citation_key']))
                        entry_type = row['entry_type']
                        # Publish only taxonomy tokens, never arbitrary content under a type field.
                        if entry_type in ('article','book','booklet','conference','inbook','incollection','inproceedings','manual','mastersthesis','misc','phdthesis','proceedings','techreport','unpublished'):
                            types[entry_type] += 1
                        else: types['other_or_missing'] += 1
                        for f in ('title','doi','journal','url'):
                            fields[f] += int(isinstance(row[f],str) and bool(row[f].strip()))
                        fields['authors'] += int(bool(row['authors']) and any(isinstance(a,str) and a.strip() for a in row['authors']))
                        fields['year_nonmissing'] += int(row['year'] is not None)
                        fields['year_plausible'] += int(type(row['year']) is int and 1000 <= row['year'] <= 2100)
                        fields['year_invalid'] += int(row['year'] is not None and not 1000 <= row['year'] <= 2100)
                decoded += batch.num_rows
                db.commit()
                need(Path(db_path).stat().st_size <= sqlite_bytes, 'sqlite_disk_budget_exceeded')
            need(decoded == file.metadata.num_rows, 'parquet_decode_count_mismatch')
            counts[name] = decoded
        def no_rows(query, code): need(db.execute(query).fetchone() is None, code)
        no_rows('''SELECT 1 FROM edges h LEFT JOIN elements e ON h.child=e.id AND h.pub=e.pub
                   LEFT JOIN elements p ON h.parent=p.id AND h.pub=p.pub WHERE e.id IS NULL OR p.id IS NULL LIMIT 1''','dangling_or_cross_paper_edge')
        no_rows("SELECT 1 FROM elements e LEFT JOIN edges h ON e.id=h.child WHERE e.kind!='document' AND h.child IS NULL LIMIT 1",'orphan_nonroot_element')
        no_rows('SELECT 1 FROM edges GROUP BY pub,version,child HAVING COUNT(*)>1 LIMIT 1','multiple_parents_in_version')
        no_rows("SELECT 1 FROM edges h JOIN elements e ON h.child=e.id WHERE e.kind='document' LIMIT 1",'document_is_child')
        no_rows("""SELECT 1 FROM edges h JOIN elements p ON h.parent=p.id
          LEFT JOIN edges a ON a.pub=h.pub AND a.version=h.version AND a.child=h.parent
          WHERE p.kind!='document' AND a.child IS NULL LIMIT 1""", 'parent_not_in_version')
        no_rows("""SELECT 1 FROM edges h JOIN elements p ON h.parent=p.id WHERE p.kind='document'
          GROUP BY h.parent HAVING COUNT(DISTINCT h.version)>1 LIMIT 1""",'root_shared_between_versions')
        for table,expected in [('elements','elems'),('bibs','bibs')]:
            no_rows(f'''SELECT 1 FROM coverage c LEFT JOIN
              (SELECT pub,COUNT(*) n FROM {table} GROUP BY pub) t ON c.pub=t.pub
              WHERE c.{expected}!=COALESCE(t.n,0) LIMIT 1''','coverage_table_count_mismatch_'+table)
        no_rows("""SELECT 1 FROM coverage c LEFT JOIN
           (SELECT pub,COUNT(*) n FROM elements WHERE kind='document' GROUP BY pub) r ON c.pub=r.pub
           WHERE c.parsed!=COALESCE(r.n,0) LIMIT 1""", 'parsed_document_root_count_mismatch')
        no_rows('''SELECT 1 FROM coverage c LEFT JOIN (SELECT pub,COUNT(*) n FROM edges GROUP BY pub) h ON c.pub=h.pub
          WHERE c.before_nodes!=c.parsed+COALESCE(h.n,0) LIMIT 1''','observed_element_occurrence_mismatch')
        kind_counts = dict(db.execute('SELECT kind,COUNT(*) FROM elements GROUP BY kind'))
        kind_papers = dict(db.execute('SELECT kind,COUNT(DISTINCT pub) FROM elements GROUP BY kind'))
        distributions = {}
        for kind in KINDS:
            values = (n for n, in db.execute('''SELECT COALESCE(n,0) FROM coverage c LEFT JOIN
                    (SELECT pub,COUNT(*) n FROM elements WHERE kind=? GROUP BY pub) t ON t.pub=c.pub''',(kind,)))
            distributions['elements_'+kind+'_per_processed_paper'] = distribution(values)
        distributions['bibtex_per_processed_paper'] = distribution(n for n, in db.execute('''SELECT COALESCE(n,0) FROM coverage c LEFT JOIN (SELECT pub,COUNT(*) n FROM bibs GROUP BY pub) t ON t.pub=c.pub'''))
        represented = distribution(n for n, in db.execute('''SELECT COALESCE(n,0) FROM coverage c LEFT JOIN
                   (SELECT pub,COUNT(DISTINCT version) n FROM edges GROUP BY pub) t ON c.pub=t.pub'''))
        depth = Counter(); represented_versions = 0
        for paper,version in db.execute('SELECT DISTINCT pub,version FROM edges ORDER BY pub,version'):
            rows = db.execute('SELECT child,parent FROM edges WHERE pub=? AND version=? LIMIT ?',(paper,version,graph_nodes+1)).fetchall()
            need(len(rows)<=graph_nodes,'single_version_graph_budget_exceeded')
            parents=dict(rows); roots=set(parents.values())-parents.keys()
            need(len(roots)==1,'version_root_count_or_cycle')
            root_id=next(iter(roots))
            need(db.execute('SELECT kind FROM elements WHERE id=?',(root_id,)).fetchone()==('document',),'non_document_root')
            children = {}; pending = {root_id:0}; visited = 0
            for child,parent in rows: children.setdefault(parent,[]).append(child)
            queue=deque([root_id])
            while queue:
                parent=queue.popleft();d=pending.pop(parent);depth[d]+=1;visited+=1
                for child in children.get(parent,[]):pending[child]=d+1;queue.append(child)
            need(visited==len(rows)+1,'cycle_or_disconnected_graph')
            represented_versions += 1
        roots_total=kind_counts.get('document',0)
        distributions['hierarchy_depth_occurrences'] = histogram(depth)
        distributions['edge_represented_versions_per_processed_paper'] = represented
        return {'rows': counts, 'elements_by_kind':{k:kind_counts.get(k,0) for k in KINDS},
                'papers_with_kind':{k:kind_papers.get(k,0) for k in KINDS},
                'bibliography_fields_present':{k:fields[k] for k in ('title','doi','journal','url','authors','year_nonmissing','year_plausible','year_invalid')}, 'entry_types':dict(types),
                'hierarchy':{'edges':counts['hierarchy'],'document_roots':roots_total,
                    'versions_with_edges':represented_versions,'root_only_versions_unattributed':roots_total-represented_versions,
                    'structure':'verified','semantic_accuracy':None},
                'distributions':distributions}
    except sqlite3.IntegrityError as exc:
        raise ReportError('duplicate_element_edge_or_citation_key') from exc
    except ReportError:
        raise
    except (OSError, ValueError) as exc:
        raise ReportError('parquet_read_failure') from exc
    finally:
        db.close()
