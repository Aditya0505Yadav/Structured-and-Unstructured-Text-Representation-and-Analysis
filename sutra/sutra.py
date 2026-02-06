"""QuerySUTRA v0.6.2 - AI-powered data analysis for structured and unstructured data"""
__version__ = "0.6.2"
__author__ = "Aditya Batta"
__all__ = ["SUTRA", "QueryResult"]

import os, sqlite3, pandas as pd, numpy as np, json, hashlib, shutil, datetime, re
from typing import Optional, Union, Dict, List
from pathlib import Path
from difflib import get_close_matches

try:
    from openai import OpenAI
    HAS_OPENAI = True
except:
    HAS_OPENAI = False

try:
    import plotly.express as px
    import plotly.graph_objects as go
    HAS_PLOTLY = True
except:
    HAS_PLOTLY = False

try:
    import PyPDF2
    HAS_PYPDF2 = True
except:
    HAS_PYPDF2 = False

try:
    import docx
    HAS_DOCX = True
except:
    HAS_DOCX = False

try:
    from sentence_transformers import SentenceTransformer
    HAS_EMBEDDINGS = True
except:
    HAS_EMBEDDINGS = False


class SUTRA:
    """SUTRA - FIXED: Considers ALL tables"""
    
    def __init__(self, api_key: Optional[str] = None, db: str = "sutra.db",
                 use_embeddings: bool = False, fuzzy_match: bool = True, 
                 cache_queries: bool = True, check_relevance: bool = False):
        
        if api_key:
            os.environ["OPENAI_API_KEY"] = api_key
        
        self.api_key = os.getenv("OPENAI_API_KEY")
        self.client = OpenAI(api_key=self.api_key) if self.api_key and HAS_OPENAI else None
        self.db_path = db
        self.conn = sqlite3.connect(db, timeout=30, check_same_thread=False)
        self.cursor = self.conn.cursor()
        self.current_table = None
        self.schema_info = {}
        self.cache_queries = cache_queries
        self.cache = {} if cache_queries else None
        self.use_embeddings = use_embeddings
        self.embedding_model = None
        self.query_embeddings = {}
        self.check_relevance = check_relevance
        self.fuzzy_match = fuzzy_match
        
        if use_embeddings and HAS_EMBEDDINGS:
            try:
                self.embedding_model = SentenceTransformer('all-MiniLM-L6-v2')
            except:
                pass
        
        self._refresh_schema()
        print(f"QuerySUTRA v{__version__} Ready")
    
    def upload(self, data: Union[str, pd.DataFrame], name: Optional[str] = None) -> 'SUTRA':
        """Upload."""
        if isinstance(data, pd.DataFrame):
            self._store(data, name or "data")
            return self
        
        path = Path(data)
        if not path.exists():
            raise FileNotFoundError(f"Not found: {data}")
        
        name = name or path.stem.replace(" ", "_").replace("-", "_")
        ext = path.suffix.lower()
        
        if ext == ".csv":
            self._store(pd.read_csv(path), name)
        elif ext in [".xlsx", ".xls"]:
            self._store(pd.read_excel(path), name)
        elif ext == ".json":
            self._store(pd.read_json(path), name)
        elif ext == ".pdf":
            self._pdf(path, name)
        elif ext == ".docx":
            self._docx(path, name)
        elif ext == ".txt":
            self._txt(path, name)
        else:
            raise ValueError(f"Unsupported: {ext}")
        
        return self
    
    def _pdf(self, path: Path, name: str):
        """PDF extraction."""
        if not HAS_PYPDF2:
            raise ImportError("pip install PyPDF2")
        
        print(f"Extracting PDF: {path.name}")
        
        with open(path, 'rb') as f:
            text = "".join([p.extract_text() + "\n" for p in PyPDF2.PdfReader(f).pages])
        
        if not self.client:
            print("ERROR: No API key!")
            return
        
        print("AI: Extracting...")
        
        entities = None
        for attempt in [1, 2, 3]:
            entities = self._extract(text, attempt)
            if entities and len(entities) > 0:
                break
            if attempt < 3:
                print(f"  Retry {attempt+1}/3...")
        
        if entities and len(entities) > 0:
            print(f"Extracted {len(entities)} entity types:")
            for etype, recs in entities.items():
                if recs and len(recs) > 0:
                    # Filter out non-dict records (GPT sometimes returns strings)
                    clean_recs = []
                    for idx, rec in enumerate(recs, 1):
                        if isinstance(rec, dict):
                            rec['id'] = idx
                            clean_recs.append(rec)
                        elif isinstance(rec, str):
                            clean_recs.append({'id': idx, 'name': rec})
                        # skip anything else
                    if clean_recs:
                        self._store(pd.DataFrame(clean_recs), f"{name}_{etype}")
                        print(f"  {etype}: {len(clean_recs)} rows")
            # After all tables are created, detect and store foreign key relationships
            self._create_foreign_keys()
            return
        
        print("Using regex fallback...")
        people = []
        emails = re.findall(r'[\w\.-]+@[\w\.-]+\.\w+', text)
        name_patterns = [
            r'(?:Employee|Name|Mr\.|Mrs\.|Ms\.|Dr\.)\s*[:\-]?\s*([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)',
            r'([A-Z][a-z]+\s+[A-Z][a-z]+)\s+(?:lives|resides|works|is based)',
        ]
        
        names = []
        for pattern in name_patterns:
            names.extend(re.findall(pattern, text))
            if len(names) >= len(emails):
                break
        
        max_people = min(len(emails), 50)
        for i in range(max_people):
            people.append({
                'id': i + 1,
                'name': names[i] if i < len(names) else f"Person {i+1}",
                'email': emails[i] if i < len(emails) else f"person{i+1}@unknown.com"
            })
        
        if people:
            self._store(pd.DataFrame(people), f"{name}_people")
            print(f"  Extracted {len(people)} people")
        else:
            lines = [l.strip() for l in text.split('\n') if l.strip()][:100]
            self._store(pd.DataFrame({'line': range(1, len(lines)+1), 'text': lines}), name)
    
    def _extract(self, text: str, attempt: int) -> Dict:
        """Extract."""
        if not self.client:
            return {}
        
        try:
            if attempt == 1:
                sys_msg = "Extract entities as JSON. Return ONLY valid JSON."
                usr_msg = f"""Extract ALL entities from this text into related tables.

Text:
{text[:15000]}

CRITICAL RULES:
1. Create multiple entity types (tables) from the text
2. EVERY child table MUST have a foreign key linking to a parent table
   - Use <parent>_id to reference the parent table's id
   - Example: if you have 'elements' and 'compounds', compounds should have 'element_id' linking to elements.id
3. ALL values must be simple types (string, number, null) - NEVER use arrays/lists as values
4. Each record must be a JSON object with key-value pairs

Example with relationships:
{{"elements":[{{"id":1,"name":"Carbon","atomic_number":6}}],"compounds":[{{"id":1,"element_id":1,"compound_name":"Glucose","formula":"C6H12O6"}}],"properties":[{{"id":1,"element_id":1,"property":"Flammable"}}]}}

Notice: compounds.element_id=1 references elements.id=1 (Carbon)

Return ONLY valid JSON:"""
            elif attempt == 2:
                sys_msg = "Return JSON."
                usr_msg = f"""Text: {text[:10000]}

Extract people:
{{"people":[{{"id":1,"name":"...","email":"..."}}]}}

JSON:"""
            else:
                sys_msg = "JSON."
                usr_msg = f"""Names/emails from: {text[:8000]}

{{"people":[{{"id":1,"name":"John","email":"j@co.com"}}]}}"""
            
            r = self.client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "system", "content": sys_msg}, {"role": "user", "content": usr_msg}],
                temperature=0,
                max_tokens=12000
            )
            
            raw = r.choices[0].message.content.strip()
            raw = raw.replace("```json", "").replace("```", "").replace("JSON:", "").strip()
            
            start = raw.find('{')
            end = raw.rfind('}') + 1
            
            if start < 0 or end <= start:
                return {}
            
            result = json.loads(raw[start:end])
            
            if isinstance(result, dict) and len(result) > 0:
                has_data = any(isinstance(v, list) and len(v) > 0 for v in result.values())
                if has_data:
                    return result
            return {}
            
        except Exception as e:
            print(f"  Attempt {attempt} failed: {str(e)[:100]}")
            return {}
    
    def _docx(self, path: Path, name: str):
        """DOCX."""
        if not HAS_DOCX:
            raise ImportError("pip install python-docx")
        doc = docx.Document(path)
        if doc.tables:
            for i, t in enumerate(doc.tables):
                data = [[cell.text.strip() for cell in row.cells] for row in t.rows]
                if data and len(data) > 1:
                    self._store(pd.DataFrame(data[1:], columns=data[0]), f"{name}_t{i+1}")
        else:
            text = "\n".join([p.text for p in doc.paragraphs])
            lines = [l.strip() for l in text.split('\n') if l.strip()]
            self._store(pd.DataFrame({'line': range(1, len(lines)+1), 'text': lines}), name)
    
    def _txt(self, path: Path, name: str):
        """TXT."""
        with open(path, 'r', encoding='utf-8') as f:
            text = f.read()
        lines = [l.strip() for l in text.split('\n') if l.strip()]
        self._store(pd.DataFrame({'line': range(1, len(lines)+1), 'text': lines}), name)
    
    def _store(self, df: pd.DataFrame, name: str):
        """Store. Flattens any list/dict values to strings for SQLite compatibility."""
        df.columns = [str(c).strip().replace(" ", "_").replace("-", "_") for c in df.columns]
        
        # Flatten list/dict values to strings — SQLite can't store Python objects
        for col in df.columns:
            df[col] = df[col].apply(
                lambda x: ', '.join(str(i) for i in x) if isinstance(x, list)
                else json.dumps(x) if isinstance(x, dict)
                else x
            )
        
        try:
            df.to_sql(name, self.conn, if_exists='replace', index=False, method='multi', chunksize=500)
        except:
            df.to_sql(name, self.conn, if_exists='replace', index=False)
        self.conn.commit()
        self.current_table = name
        self._refresh_schema()
        print(f"  {name}: {len(df)} rows")
    
    def _create_foreign_keys(self, silent=False):
        """Detect foreign key relationships between tables by matching column naming patterns.
        e.g., 'person_id' in work_experience -> 'id' in people table."""
        tables = self._get_tables()
        
        # Build a map of potential parent tables by looking for 'id' columns
        # e.g., employee_data_people has 'id' -> can be referenced as person_id, people_id
        parent_map = {}  # Maps potential FK column names -> (parent_table, parent_pk)
        for t in tables:
            self.cursor.execute(f"PRAGMA table_info({t})")
            cols = {r[1]: r[2] for r in self.cursor.fetchall()}
            if 'id' in cols:
                # Generate possible FK names from table name
                # e.g., 'employee_data_people' -> 'person_id', 'people_id'
                parts = t.split('_')
                for part in parts:
                    # singular form guesses
                    fk_name = f"{part}_id"
                    parent_map[fk_name] = (t, 'id')
                    # Handle plural -> singular (people -> person)
                    if part.endswith('ies'):
                        parent_map[f"{part[:-3]}y_id"] = (t, 'id')
                    elif part.endswith('es'):
                        parent_map[f"{part[:-2]}_id"] = (t, 'id')
                    elif part.endswith('s'):
                        parent_map[f"{part[:-1]}_id"] = (t, 'id')
                # Also try full table name as FK
                parent_map[f"{t}_id"] = (t, 'id')
        
        # Now scan all tables for columns matching FK patterns
        self.foreign_keys = {}  # table -> [(fk_col, parent_table, parent_col)]
        for t in tables:
            self.cursor.execute(f"PRAGMA table_info({t})")
            cols = [r[1] for r in self.cursor.fetchall()]
            fks = []
            for col in cols:
                if col in parent_map:
                    parent_table, parent_col = parent_map[col]
                    if parent_table != t:  # Don't self-reference
                        fks.append((col, parent_table, parent_col))
            if fks:
                self.foreign_keys[t] = fks
        
        if self.foreign_keys and not silent:
            print(f"\n🔗 Detected relationships:")
            for t, fks in self.foreign_keys.items():
                for fk_col, parent_table, parent_col in fks:
                    print(f"   {t}.{fk_col} → {parent_table}.{parent_col}")
    
    def ask(self, q: str, viz: Union[bool, str] = False, table: Optional[str] = None) -> 'QueryResult':
        """
        Query - FIXED: Considers ALL tables, picks best one or joins multiple.
        """
        if not self.client:
            return QueryResult(False, "", pd.DataFrame(), None, "No API")
        
        print(f"\nQuestion: {q}")
        
        # Ensure foreign key relationships are detected
        if not hasattr(self, 'foreign_keys') or not self.foreign_keys:
            self._create_foreign_keys(silent=True)
        
        # FIXED: If no table specified, let AI pick the right one(s)
        if not table:
            # Get ALL table schemas
            all_schemas = {}
            for tbl in self._get_tables():
                all_schemas[tbl] = {
                    'columns': list(self.schema_info.get(tbl, {}).keys()),
                    'row_count': pd.read_sql_query(f"SELECT COUNT(*) FROM {tbl}", self.conn).iloc[0, 0]
                }
            
            # Let AI decide which table(s) to use
            sql = self._gen_sql_smart(q, all_schemas)
        else:
            # Use specified table
            sql = self._gen_sql(q, table)
        
        if self.fuzzy_match:
            q = self._fuzzy(q, table or self._get_tables()[0])
        
        print(f"SQL: {sql}")
        
        try:
            df = pd.read_sql_query(sql, self.conn)
            print(f"Success! {len(df)} rows")
            fig = self._viz(df, q, viz if isinstance(viz, str) else "auto") if viz else None
            r = QueryResult(True, sql, df, fig)
            
            if self.use_embeddings and self.embedding_model:
                self._store_cache(q, table or "all", r)
            
            return r
        except Exception as e:
            print(f"Error: {e}")
            return QueryResult(False, sql, pd.DataFrame(), None, str(e))
    
    def _get_relationship_context(self) -> str:
        """Build a clear relationship context string for the AI prompt."""
        if not hasattr(self, 'foreign_keys') or not self.foreign_keys:
            # Try to detect relationships if not already done
            self._create_foreign_keys(silent=True)
        
        if not hasattr(self, 'foreign_keys') or not self.foreign_keys:
            return ""
        
        lines = ["\n=== TABLE RELATIONSHIPS (FOREIGN KEYS) ==="]
        lines.append("Use these to JOIN tables when a question needs data from multiple tables:")
        for t, fks in self.foreign_keys.items():
            for fk_col, parent_table, parent_col in fks:
                lines.append(f"  {t}.{fk_col} → {parent_table}.{parent_col}")
                lines.append(f"    JOIN syntax: JOIN {parent_table} ON {t}.{fk_col} = {parent_table}.{parent_col}")
        lines.append("=" * 50)
        return "\n".join(lines)
    
    def _gen_sql_smart(self, q: str, all_schemas: Dict) -> str:
        """
        FIXED: Generate SQL considering ALL tables and their relationships.
        """
        # Build context with ALL tables
        schema_context = "Database has these tables:\n"
        for tbl, info in all_schemas.items():
            schema_context += f"\n{tbl} ({info['row_count']} rows):\n"
            schema_context += f"  Columns: {', '.join(info['columns'])}\n"
        
        # Add relationship context
        relationship_context = self._get_relationship_context()
        
        # Add sample data from ALL tables (not just first 3)
        samples = ""
        for tbl in list(all_schemas.keys())[:6]:  # Show more tables
            try:
                sample_df = pd.read_sql_query(f"SELECT * FROM {tbl} LIMIT 2", self.conn)
                samples += f"\nSample from {tbl}:\n{sample_df.to_string(index=False)}\n"
            except:
                pass
        
        prompt = f"""You are an expert SQL query generator.

{schema_context}
{relationship_context}
{samples}

Question: {q}

CRITICAL INSTRUCTIONS - FOLLOW THESE STEPS:

STEP 1: READ THE TABLE RELATIONSHIPS SECTION ABOVE.
        Those show you exactly how tables connect via foreign keys.

STEP 2: IDENTIFY WHICH TABLES HAVE THE DATA NEEDED.
        - Person info (name, email, city, state) → look in *_people table
        - Work info (company, position, start_date) → look in *_work_experience table  
        - Skills, education, etc. → look in their respective tables

STEP 3: IF THE QUESTION NEEDS DATA FROM MULTIPLE TABLES, YOU MUST USE JOIN.
        Use the foreign key relationships shown above.
        Example: If work_experience has person_id and people has id:
        JOIN people ON work_experience.person_id = people.id

STEP 4: WRITE THE QUERY.
        - Use table aliases for readability
        - Qualify ALL column names with table alias to avoid ambiguity
        - For "who" / "which person" questions, ALWAYS join to the people table to get names
        - For "from <state>" or "in <city>" questions, the location is in the people table, JOIN to it
        - For "count by state" or "group by state", the state column is in the people table, JOIN to it

EXAMPLES:
❌ WRONG: SELECT COUNT(*) FROM work_experience GROUP BY company
   (when asked "count by state" - state is NOT in work_experience!)

✅ CORRECT: SELECT p.state, COUNT(*) as employee_count 
            FROM work_experience w 
            JOIN people p ON w.person_id = p.id 
            GROUP BY p.state

❌ WRONG: SELECT * FROM work_experience WHERE company LIKE '%FL%'
   (when asked "how many from FL" - FL is a state, not a company!)

✅ CORRECT: SELECT COUNT(*) as count 
            FROM people p 
            WHERE p.state = 'FL'

Return ONLY the executable SQL query. No explanations, no markdown, no code blocks:"""
        
        r = self.client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": "You are an expert SQL query generator. ALWAYS use JOIN when data is spread across multiple tables. ALWAYS check which table a column belongs to before using it. State, city, name are typically in people tables. Position, company are in work_experience tables. Return ONLY executable SQL."},
                {"role": "user", "content": prompt}
            ],
            temperature=0
        )
        return r.choices[0].message.content.strip().replace("```sql", "").replace("```", "").strip()
    
    def _fuzzy(self, q: str, t: str) -> str:
        """Fuzzy."""
        try:
            cols = [c for c, d in self.schema_info.get(t, {}).items() if 'TEXT' in d]
            if not cols:
                return q
            for col in cols[:2]:
                df = pd.read_sql_query(f"SELECT DISTINCT {col} FROM {t} LIMIT 100", self.conn)
                vals = [str(v) for v in df[col].dropna()]
                words = q.split()
                for i, w in enumerate(words):
                    m = get_close_matches(w, vals, n=1, cutoff=0.6)
                    if m and w != m[0]:
                        words[i] = m[0]
                q = " ".join(words)
            return q
        except:
            return q
    
    def _check_cache(self, q: str, t: str) -> Optional['QueryResult']:
        """Cache."""
        if not self.query_embeddings:
            return None
        emb = self.embedding_model.encode([q])[0]
        best, sim = None, 0.85
        for cq, d in self.query_embeddings.items():
            if d['table'] != t:
                continue
            s = np.dot(emb, d['embedding']) / (np.linalg.norm(emb) * np.linalg.norm(d['embedding']))
            if s > sim:
                sim, best = s, cq
        return self.query_embeddings[best]['result'] if best else None
    
    def _store_cache(self, q: str, t: str, r: 'QueryResult'):
        """Store."""
        emb = self.embedding_model.encode([q])[0]
        self.query_embeddings[q] = {'table': t, 'embedding': emb, 'result': r}
    
    def _viz(self, df: pd.DataFrame, title: str, vt: str):
        """Smart visualization - picks the best chart type based on data shape."""
        if not HAS_PLOTLY:
            print("⚠️ Install plotly for visualizations: pip install plotly")
            return None
        if df is None or df.empty or len(df) < 2:
            return None
        
        try:
            num_cols = df.select_dtypes(include=[np.number]).columns.tolist()
            cat_cols = df.select_dtypes(include=['object']).columns.tolist()
            
            fig = None
            
            # User explicitly requested a chart type
            if vt == "pie" and cat_cols and num_cols:
                fig = px.pie(df, names=cat_cols[0], values=num_cols[0], title=title)
            elif vt == "line" and num_cols:
                x = cat_cols[0] if cat_cols else df.index
                fig = px.line(df, x=x, y=num_cols[0], title=title)
            elif vt == "scatter" and len(num_cols) >= 2:
                fig = px.scatter(df, x=num_cols[0], y=num_cols[1], title=title)
            elif vt == "bar" and cat_cols and num_cols:
                fig = px.bar(df, x=cat_cols[0], y=num_cols[0], title=title)
            
            # Auto-detect best chart
            elif vt == "auto":
                if cat_cols and num_cols:
                    unique_cats = df[cat_cols[0]].nunique()
                    if unique_cats <= 8 and len(num_cols) == 1:
                        # Few categories + 1 number = pie chart
                        fig = px.pie(df, names=cat_cols[0], values=num_cols[0], title=title)
                    elif unique_cats <= 20:
                        # Moderate categories = bar chart
                        fig = px.bar(df, x=cat_cols[0], y=num_cols[0], title=title,
                                     color=cat_cols[0] if unique_cats <= 10 else None)
                    else:
                        # Many categories = horizontal bar (top 20)
                        top_df = df.nlargest(20, num_cols[0]) if num_cols else df.head(20)
                        fig = px.bar(top_df, y=cat_cols[0], x=num_cols[0], title=f"{title} (Top 20)",
                                     orientation='h')
                elif len(num_cols) >= 2:
                    # Two+ numbers = scatter
                    fig = px.scatter(df, x=num_cols[0], y=num_cols[1], title=title,
                                     text=cat_cols[0] if cat_cols else None)
                elif len(num_cols) == 1:
                    # Single number column = histogram
                    fig = px.histogram(df, x=num_cols[0], title=title)
                elif cat_cols:
                    # Only categories = value counts bar
                    counts = df[cat_cols[0]].value_counts().head(15)
                    fig = px.bar(x=counts.index, y=counts.values, title=title,
                                 labels={'x': cat_cols[0], 'y': 'Count'})
            
            if fig:
                fig.update_layout(
                    template='plotly_white',
                    title_font_size=14,
                    margin=dict(l=40, r=40, t=60, b=40)
                )
                fig.show()
                return fig
            return None
        except Exception as e:
            print(f"⚠️ Visualization error: {e}")
            return None
    
    def tables(self) -> Dict:
        """Tables."""
        t = self._get_tables()
        print("\n" + "="*70)
        print("TABLES")
        print("="*70)
        if not t:
            print("No tables")
            return {}
        r = {}
        for i, tb in enumerate(t, 1):
            cnt = pd.read_sql_query(f"SELECT COUNT(*) FROM {tb}", self.conn).iloc[0, 0]
            cols = list(self.schema_info.get(tb, {}).keys())
            print(f" {i}. {tb}: {cnt} rows, {len(cols)} cols")
            r[tb] = {'rows': cnt, 'columns': cols}
        print("="*70)
        return r
    
    def schema(self, table: Optional[str] = None) -> Dict:
        """Schema."""
        if not self.schema_info:
            self._refresh_schema()
        print("\n" + "="*70)
        print("SCHEMA")
        print("="*70)
        r = {}
        for t in ([table] if table else self.schema_info.keys()):
            if t in self.schema_info:
                cnt = pd.read_sql_query(f"SELECT COUNT(*) FROM {t}", self.conn).iloc[0, 0]
                print(f"\n{t}: {cnt} records")
                for c, d in self.schema_info[t].items():
                    print(f"  - {c:<30} {d}")
                r[t] = {'records': cnt, 'columns': self.schema_info[t]}
        print("="*70)
        return r
    
    def peek(self, table: Optional[str] = None, n: int = 5) -> pd.DataFrame:
        """Preview."""
        t = table or self.current_table
        if not t:
            return pd.DataFrame()
        df = pd.read_sql_query(f"SELECT * FROM {t} LIMIT {n}", self.conn)
        print(f"\nSample from '{t}':")
        print(df.to_string(index=False))
        return df
    
    def sql(self, query: str, viz: Union[bool, str] = False) -> 'QueryResult':
        """SQL."""
        try:
            df = pd.read_sql_query(query, self.conn)
            print(f"Success! {len(df)} rows")
            fig = self._viz(df, "Result", viz if isinstance(viz, str) else "auto") if viz else None
            return QueryResult(True, query, df, fig)
        except Exception as e:
            return QueryResult(False, query, pd.DataFrame(), None, str(e))
    
    def save_to_mysql(self, host: str, user: str, password: str, database: str, port: int = 3306):
        """MySQL."""
        try:
            from sqlalchemy import create_engine
            import mysql.connector
        except:
            raise ImportError("pip install QuerySUTRA[mysql]")
        
        print(f"Exporting to MySQL: {database}")
        
        try:
            tc = mysql.connector.connect(host=host, user=user, password=password, port=port)
            tc.cursor().execute(f"CREATE DATABASE IF NOT EXISTS `{database}`")
            tc.commit()
            tc.close()
        except Exception as e:
            print(f"  Warning creating database: {e}")
        
        url = f"mysql+mysqlconnector://{user}:{password}@{host}:{port}/{database}"
        engine = create_engine(url)
        
        for t in self._get_tables():
            df = pd.read_sql_query(f"SELECT * FROM {t}", self.conn)
            # Use raw mysql.connector for max compatibility
            mc = mysql.connector.connect(host=host, user=user, password=password, database=database, port=port)
            cursor = mc.cursor()
            
            # Drop and create table
            cursor.execute(f"DROP TABLE IF EXISTS `{t}`")
            
            # Build CREATE TABLE
            col_defs = []
            for col in df.columns:
                dtype = str(df[col].dtype)
                if 'int' in dtype:
                    col_defs.append(f"`{col}` INT")
                elif 'float' in dtype:
                    col_defs.append(f"`{col}` DECIMAL(10,2)")
                else:
                    col_defs.append(f"`{col}` TEXT")
            
            create_sql = f"CREATE TABLE `{t}` ({', '.join(col_defs)})"
            cursor.execute(create_sql)
            
            # Insert rows
            if len(df) > 0:
                placeholders = ', '.join(['%s'] * len(df.columns))
                insert_sql = f"INSERT INTO `{t}` ({', '.join([f'`{c}`' for c in df.columns])}) VALUES ({placeholders})"
                rows = [tuple(None if pd.isna(v) else v for v in row) for row in df.values.tolist()]
                cursor.executemany(insert_sql, rows)
            
            mc.commit()
            cursor.close()
            mc.close()
            print(f"  {t}: {len(df)} rows")
        
        print("Done!")
        return self
    
    def export_db(self, path: str, format: str = "sqlite"):
        """Export."""
        if format == "sqlite":
            shutil.copy2(self.db_path, path)
        elif format == "json":
            data = {t: pd.read_sql_query(f"SELECT * FROM {t}", self.conn).to_dict('records') for t in self._get_tables()}
            with open(path, 'w') as f:
                json.dump(data, f, indent=2, default=str)
        print(f"Saved: {path}")
        return self
    
    @classmethod
    def load_from_db(cls, db_path: str, api_key: Optional[str] = None, **kwargs):
        """Load."""
        if not Path(db_path).exists():
            raise FileNotFoundError(f"Not found: {db_path}")
        return cls(api_key=api_key, db=db_path, **kwargs)
    
    @classmethod
    def connect_mysql(cls, host: str, user: str, password: str, database: str, port: int = 3306, api_key: Optional[str] = None, **kwargs):
        """MySQL."""
        try:
            from sqlalchemy import create_engine
            import mysql.connector
        except:
            raise ImportError("pip install QuerySUTRA[mysql]")
        
        try:
            tc = mysql.connector.connect(host=host, user=user, password=password, port=port)
            tc.cursor().execute(f"CREATE DATABASE IF NOT EXISTS {database}")
            tc.close()
        except:
            pass
        
        engine = create_engine(f"mysql+mysqlconnector://{user}:{password}@{host}:{port}/{database}")
        temp_db = f"mysql_{database}.db"
        instance = cls(api_key=api_key, db=temp_db, **kwargs)
        
        tables = pd.read_sql_query("SHOW TABLES", engine).iloc[:, 0].tolist()
        for t in tables:
            pd.read_sql_query(f"SELECT * FROM {t}", engine).to_sql(t, instance.conn, if_exists='replace', index=False)
        
        instance._refresh_schema()
        print(f"Connected! {len(tables)} tables")
        return instance
    
    def _gen_sql(self, q: str, t: str) -> str:
        """SQL for single table."""
        schema = self.schema_info.get(t, {})
        sample = pd.read_sql_query(f"SELECT * FROM {t} LIMIT 3", self.conn).to_string(index=False)
        cols = ", ".join([f"{c} ({d})" for c, d in schema.items()])
        
        r = self.client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": "SQL expert. Return only SQL."},
                {"role": "user", "content": f"Table: {t}\nColumns: {cols}\nSample:\n{sample}\n\nQ: {q}\n\nSQL:"}
            ],
            temperature=0
        )
        return r.choices[0].message.content.strip().replace("```sql", "").replace("```", "").strip()
    
    def _get_tables(self) -> List[str]:
        """Tables."""
        self.cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
        return [r[0] for r in self.cursor.fetchall()]
    
    def _refresh_schema(self):
        """Refresh schema info."""
        self.schema_info = {}
        for t in self._get_tables():
            self.cursor.execute(f"PRAGMA table_info({t})")
            self.schema_info[t] = {r[1]: r[2] for r in self.cursor.fetchall()}
    
    def close(self):
        if self.conn:
            self.conn.close()
    
    def __enter__(self):
        return self
    
    def __exit__(self, *args):
        self.close()
    
    def __repr__(self):
        return f"SUTRA(tables={len(self.schema_info)})"


class QueryResult:
    """Result."""
    def __init__(self, success: bool, sql: str, data: pd.DataFrame, viz, error: str = None):
        self.success, self.sql, self.data, self.viz, self.error = success, sql, data, viz, error
    
    def __repr__(self):
        return f"QueryResult(rows={len(self.data)})" if self.success else f"QueryResult(error='{self.error}')"
    
    def show(self):
        print(self.data if self.success else f"Error: {self.error}")
        return self
