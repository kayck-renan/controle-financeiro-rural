import hashlib
import logging
import math
import os
import re
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from .models import Classificacao, MovimentoContas, ParcelaContas, Pessoas

logger = logging.getLogger(__name__)

# Stopwords em português para limpeza lexical no RAG Simples e TF-IDF local
STOPWORDS_PT = {
    "a", "o", "as", "os", "um", "uma", "uns", "umas", "de", "do", "da", "dos", "das",
    "em", "no", "na", "nos", "nas", "por", "para", "com", "sem", "sob", "sobre",
    "e", "ou", "mas", "que", "qual", "quais", "quem", "onde", "como", "quando",
    "quanto", "quantos", "quantas", "se", "ao", "aos", "à", "às", "pelo", "pela",
    "pelos", "pelas", "é", "são", "foi", "foram", "ser", "estar", "está", "estão",
    "tem", "têm", "há", "havia", "ter", "possui", "existe", "existem", "me", "te",
    "lhe", "nos", "meu", "minha", "seu", "sua", "esse", "essa", "este", "esta",
    "isso", "isto", "aquele", "aquela", "todo", "toda", "todos", "todas", "mais",
    "menos", "muito", "muita", "muitos", "muitas", "já", "ainda", "também", "só",
    "sim", "não", "nao", "entre", "até", "ate", "desde", "após", "apos", "diga",
    "mostre", "liste", "buscar", "busque", "quero", "saber", "banco", "dados",
}

# Mapa de expansão semântica para o vetorizador local (fallback quando não há chave Gemini)
SEMANTIC_SYNONYMS = {
    "gasto": ["despesa", "apagar", "pagar", "compra", "custo", "saida"],
    "gastos": ["despesa", "apagar", "pagar", "compra", "custo"],
    "despesa": ["apagar", "pagar", "gasto", "compra", "custo", "fornecedor"],
    "despesas": ["apagar", "pagar", "gasto", "compra", "custo", "fornecedor"],
    "pagar": ["apagar", "despesa", "pendente", "parcela", "vencimento", "fornecedor"],
    "divida": ["apagar", "pagar", "pendente", "parcela", "vencimento"],
    "receber": ["areceber", "receita", "venda", "cliente", "faturamento", "entrada"],
    "receita": ["areceber", "receber", "venda", "safra", "graos", "cliente"],
    "receitas": ["areceber", "receber", "venda", "safra", "graos", "cliente"],
    "ganho": ["areceber", "receber", "receita", "venda", "saldo"],
    "lucro": ["saldo", "receita", "areceber", "despesa", "apagar"],
    "trator": ["maquina", "maquinas", "manutencao", "operacao", "pecas", "combustivel", "graxa", "rolamento"],
    "maquina": ["trator", "maquinas", "manutencao", "operacao", "pecas", "iguacu"],
    "maquinario": ["trator", "maquina", "manutencao", "operacao", "pecas", "iguacu"],
    "peca": ["pecas", "manutencao", "operacao", "rolamento", "anel", "graxa", "trator"],
    "pecas": ["peca", "manutencao", "operacao", "rolamento", "anel", "graxa", "trator"],
    "lubrificante": ["graxa", "combustivel", "manutencao", "operacao"],
    "plantio": ["insumos", "agricolas", "semente", "adubo", "fertilizante", "defensivo"],
    "safra": ["graos", "soja", "milho", "venda", "insumos", "colheita"],
    "soja": ["graos", "venda", "receita", "safra", "milho"],
    "milho": ["graos", "venda", "receita", "safra", "soja"],
    "graos": ["soja", "milho", "venda", "receita", "safra"],
    "produtor": ["faturado", "fazenda", "cliente", "ciclano", "beltrano"],
    "fazenda": ["produtor", "faturado", "fornecedor", "santa", "helena"],
    "fornecedor": ["pessoa", "empresa", "cnpj", "emitente", "apagar"],
    "cliente": ["pessoa", "comprador", "areceber", "receber", "cooperativa"],
    "nota": ["nf", "documento", "danfe", "movimento", "emissao"],
    "fatura": ["nf", "documento", "parcela", "vencimento", "movimento"],
    "boleto": ["parcela", "vencimento", "pendente", "pago", "pagar"],
    "atrasado": ["vencimento", "pendente", "parcela"],
    "aberto": ["pendente", "parcela", "ativo"],
    "categoria": ["classificacao", "classificacoes", "macrocategoria", "tipo"],
    "categorias": ["classificacao", "classificacoes", "macrocategoria", "tipo"],
}


def _strip_accents(text: str) -> str:
    """Remove acentuação preservando caracteres alfanuméricos."""
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def _normalize_text(text: str) -> str:
    """Normaliza texto para minúsculas sem acentos."""
    return _strip_accents(text or "").lower()


def _tokenize(text: str, remove_stopwords: bool = True) -> List[str]:
    """Tokeniza texto normalizado em palavras e identificadores numéricos."""
    norm = _normalize_text(text)
    tokens = re.findall(r"[a-z0-9]+(?:[./-][a-z0-9]+)*", norm)
    result = []
    for tok in tokens:
        # Também separa pontuação interna para facilitar casamento de NF/CPF/CNPJ
        parts = [p for p in re.split(r"[./-]+", tok) if p]
        candidates = [tok] + (parts if len(parts) > 1 else [])
        for c in candidates:
            if remove_stopwords and c in STOPWORDS_PT:
                continue
            if len(c) >= 2 or c.isdigit():
                result.append(c)
    return result


def _is_invalid_api_key_error(exc: Exception) -> bool:
    """Identifica erro definitivo de chave da API Gemini inválida para evitar retentativas inúteis."""
    msg = str(exc)
    return "API_KEY_INVALID" in msg or "API key not valid" in msg


def _cosine_similarity(vec_a: List[float], vec_b: List[float]) -> float:
    """Calcula a similaridade de cosseno entre dois vetores numéricos."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class RuralRAGService:
    """
    Serviço de Consulta Inteligente ao Banco de Dados com RAG (3ª Etapa):
    - RAG Simples: recuperação lexical por palavras-chave e pontuação direta.
    - RAG Embeddings: recuperação semântica por vetores (Gemini Embeddings com fallback vetorial local).
    - Geração de resposta elaborada via LLM (Google Gemini com fallback local estruturado).
    """

    # Cache em memória dos vetores de documentos (evita recomputar embeddings repetidos)
    _embedding_cache: Dict[str, Tuple[str, List[float]]] = {}

    @classmethod
    def build_database_documents(cls) -> List[Dict[str, Any]]:
        """
        Constrói a base de documentos textuais a partir das tabelas reais do banco de dados:
        Pessoas, Classificacao, MovimentoContas, ParcelaContas e um Resumo Consolidado.
        """
        docs: List[Dict[str, Any]] = []

        pessoas = list(Pessoas.objects.all().order_by("id"))
        classificacoes = list(Classificacao.objects.all().order_by("id"))
        movimentos = list(
            MovimentoContas.objects.select_related("pessoa", "faturado")
            .prefetch_related("classificacoes", "parcelas")
            .order_by("-data_emissao", "-id")
        )
        parcelas = list(
            ParcelaContas.objects.select_related("movimento", "movimento__pessoa")
            .order_by("data_vencimento", "id")
        )

        # 1. Documento de Resumo Financeiro Geral
        total_pagar = sum(
            float(m.valor_total) for m in movimentos if m.tipo == "APAGAR" and m.status == "ATIVO"
        )
        total_receber = sum(
            float(m.valor_total) for m in movimentos if m.tipo == "ARECEBER" and m.status == "ATIVO"
        )
        saldo = total_receber - total_pagar
        qtd_pessoas_ativas = sum(1 for p in pessoas if p.status == "ATIVO")
        qtd_class_ativas = sum(1 for c in classificacoes if c.status == "ATIVO")
        qtd_mov_ativos = sum(1 for m in movimentos if m.status == "ATIVO")
        qtd_parc_pendentes = sum(
            1 for pr in parcelas if pr.status == "ATIVO" and pr.status_pagamento == "PENDENTE"
        )

        resumo_texto = (
            f"Resumo Geral do Banco de Dados Financeiro Rural: "
            f"Total de Contas a Pagar (Despesas ativas): R$ {total_pagar:,.2f}. "
            f"Total de Contas a Receber (Receitas ativas): R$ {total_receber:,.2f}. "
            f"Saldo Operacional (Receitas menos Despesas): R$ {saldo:,.2f}. "
            f"Quantidade de Pessoas cadastradas ativas: {qtd_pessoas_ativas} (de {len(pessoas)} no total). "
            f"Quantidade de Classificações ativas: {qtd_class_ativas}. "
            f"Quantidade de Movimentos Financeiros ativos: {qtd_mov_ativos}. "
            f"Quantidade de Parcelas pendentes ativas: {qtd_parc_pendentes}."
        )
        docs.append({
            "doc_id": "RESUMO:0",
            "tabela": "Resumo Geral",
            "registro_id": 0,
            "titulo": "Resumo Financeiro Consolidado do Sistema",
            "conteudo": resumo_texto,
        })

        # 2. Documentos de Pessoas
        for p in pessoas:
            texto = (
                f"Pessoa ID {p.id} ({p.get_tipo_display()}, Status: {p.status}): "
                f"Razão Social / Nome: {p.razao_social}. "
                f"Nome Fantasia: {p.nome_fantasia or 'Não informado'}. "
                f"CPF/CNPJ: {p.cpf_cnpj or 'Não informado'}. "
                f"E-mail: {p.email or 'Não informado'}. "
                f"Telefone: {p.telefone or 'Não informado'}."
            )
            docs.append({
                "doc_id": f"PESSOAS:{p.id}",
                "tabela": "Pessoas",
                "registro_id": p.id,
                "titulo": f"{p.razao_social} ({p.get_tipo_display()})",
                "conteudo": texto,
            })

        # 3. Documentos de Classificações
        for c in classificacoes:
            texto = (
                f"Classificação Contábil ID {c.id} ({c.get_tipo_display()}, Status: {c.status}): "
                f"Descrição: {c.descricao}. "
                f"Observações: {c.observacoes or 'Sem observações adicionais'}."
            )
            docs.append({
                "doc_id": f"CLASSIFICACAO:{c.id}",
                "tabela": "Classificações",
                "registro_id": c.id,
                "titulo": f"{c.descricao} ({c.get_tipo_display()})",
                "conteudo": texto,
            })

        # 4. Documentos de Movimentos de Contas
        for m in movimentos:
            cats = ", ".join(c.descricao for c in m.classificacoes.all()) or "Sem classificação"
            faturado_txt = (
                f"{m.faturado.razao_social} (CPF/CNPJ: {m.faturado.cpf_cnpj or 'N/I'})"
                if m.faturado
                else "Não informado"
            )
            parc_resumo = "; ".join(
                f"Parcela {pr.identificacao} venc. {pr.data_vencimento.strftime('%d/%m/%Y')} "
                f"R$ {float(pr.valor):,.2f} [{pr.status_pagamento}]"
                for pr in m.parcelas.all()
            ) or "Sem parcelas registradas"
            tipo_desc = "Despesa / Conta a Pagar" if m.tipo == "APAGAR" else "Receita / Conta a Receber"

            texto = (
                f"Movimento Financeiro ID {m.id} ({m.get_tipo_display()} - {tipo_desc}, Status: {m.status}): "
                f"Documento / Nota Fiscal (NF): {m.documento_numero or 'S/N'} (Série {m.serie}). "
                f"Data de Emissão: {m.data_emissao.strftime('%d/%m/%Y')} ({m.data_emissao.isoformat()}). "
                f"Valor Total: R$ {float(m.valor_total):,.2f}. "
                f"Pessoa / Fornecedor / Cliente: {m.pessoa.razao_social} (CPF/CNPJ: {m.pessoa.cpf_cnpj or 'N/I'}). "
                f"Faturado / Produtor: {faturado_txt}. "
                f"Classificações contábeis: {cats}. "
                f"Descrição / Produtos e Serviços: {m.descricao or 'Não informada'}. "
                f"Parcelas vinculadas: {parc_resumo}."
            )
            docs.append({
                "doc_id": f"MOVIMENTO:{m.id}",
                "tabela": "Movimentos de Contas",
                "registro_id": m.id,
                "titulo": f"{m.get_tipo_display()} #{m.id} • {m.pessoa.razao_social} (NF {m.documento_numero or 'S/N'})",
                "conteudo": texto,
            })

        # 5. Documentos individuais de Parcelas
        for pr in parcelas:
            mov = pr.movimento
            texto = (
                f"Parcela ID {pr.id} do Movimento #{mov.id} ({mov.get_tipo_display()}, NF {mov.documento_numero or 'S/N'}): "
                f"Pessoa: {mov.pessoa.razao_social}. "
                f"Identificação: {pr.identificacao} (Nº {pr.numero_parcela}). "
                f"Data de Vencimento: {pr.data_vencimento.strftime('%d/%m/%Y')} ({pr.data_vencimento.isoformat()}). "
                f"Valor da Parcela: R$ {float(pr.valor):,.2f}. "
                f"Situação de Pagamento: {pr.status_pagamento}. Status do Registro: {pr.status}."
            )
            docs.append({
                "doc_id": f"PARCELA:{pr.id}",
                "tabela": "Parcelas",
                "registro_id": pr.id,
                "titulo": f"Parcela {pr.identificacao} (Mov #{mov.id}) • Venc. {pr.data_vencimento.strftime('%d/%m/%Y')}",
                "conteudo": texto,
            })

        return docs

    # =========================================================================
    # RAG SIMPLES (BUSCA LEXICAL / PALAVRAS-CHAVE)
    # =========================================================================
    @classmethod
    def buscar_rag_simples(
        cls,
        pergunta: str,
        docs: List[Dict[str, Any]],
        top_k: int = 6,
    ) -> Dict[str, Any]:
        """
        Executa recuperação lexical direta (palavras-chave exatas e parciais)
        sobre os registros do banco de dados.
        """
        t0 = time.perf_counter()
        query_norm = _normalize_text(pergunta)
        query_tokens = _tokenize(pergunta, remove_stopwords=True)
        unique_tokens = list(dict.fromkeys(query_tokens))

        scored_docs: List[Dict[str, Any]] = []

        for doc in docs:
            doc_norm = _normalize_text(doc["conteudo"])
            title_norm = _normalize_text(doc["titulo"])
            doc_tokens = set(_tokenize(doc["conteudo"], remove_stopwords=False))

            matched_terms: List[str] = []
            score = 0.0

            # Frase literal completa (bônus alto se aparecer no texto)
            if len(query_norm) >= 4 and query_norm in doc_norm:
                score += 5.0

            for tok in unique_tokens:
                if tok in doc_tokens:
                    score += 3.0
                    matched_terms.append(tok)
                elif tok in title_norm:
                    score += 2.5
                    matched_terms.append(tok)
                elif len(tok) >= 4 and tok in doc_norm:
                    score += 1.5
                    matched_terms.append(tok)
                else:
                    # Prefixo lexical simples (ex: "fornecedor" vs "fornecedores", "parcela" vs "parcelas")
                    prefix = tok[:5] if len(tok) >= 5 else tok
                    if len(prefix) >= 4 and any(dt.startswith(prefix) for dt in doc_tokens):
                        score += 1.0
                        matched_terms.append(f"{tok}~")

            # Bônus leve para perguntas agregadas / totais acertarem o documento de resumo
            if doc["doc_id"] == "RESUMO:0" and any(
                w in query_norm for w in ["total", "saldo", "resumo", "quanto", "quantos", "quantas", "geral"]
            ):
                score += 3.5
                if "resumo" not in matched_terms:
                    matched_terms.append("resumo")

            if score > 0:
                scored_docs.append({
                    **doc,
                    "score": round(score, 4),
                    "matched_terms": list(dict.fromkeys(matched_terms)),
                })

        scored_docs.sort(key=lambda d: (-d["score"], d["doc_id"]))
        recuperados = scored_docs[:top_k]

        # Se nenhuma palavra-chave casou, ainda inclui o resumo geral como contexto mínimo
        if not recuperados and docs:
            recuperados = [{**docs[0], "score": 0.1, "matched_terms": ["fallback_resumo"]}]

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        return {
            "metodo": "RAG Simples (Busca Lexical por Palavras-chave)",
            "tokens_consulta": unique_tokens,
            "documentos_recuperados": recuperados,
            "tempo_busca_ms": elapsed_ms,
        }

    # =========================================================================
    # RAG EMBEDDINGS (BUSCA SEMÂNTICA VETORIAL)
    # =========================================================================
    @classmethod
    def _gerar_embeddings_gemini(
        cls,
        pergunta: str,
        docs: List[Dict[str, Any]],
        api_key: str,
    ) -> Optional[Tuple[List[float], List[List[float]], str]]:
        """
        Gera embeddings reais via Google Gemini Embeddings API
        (text-embedding-004 ou gemini-embedding-001) com cache em memória por conteúdo.
        """
        from google import genai

        client = genai.Client(api_key=api_key.strip())
        models_to_try = ["gemini-embedding-001", "text-embedding-004"]

        for model_name in models_to_try:
            try:
                # Verifica quais documentos ainda não estão em cache para esse modelo
                doc_vectors: List[Optional[List[float]]] = [None] * len(docs)
                missing_indices: List[int] = []
                missing_texts: List[str] = []

                for idx, doc in enumerate(docs):
                    content_hash = hashlib.sha256(
                        f"{model_name}:{doc['conteudo']}".encode("utf-8")
                    ).hexdigest()
                    cached = cls._embedding_cache.get(doc["doc_id"])
                    if cached and cached[0] == content_hash:
                        doc_vectors[idx] = cached[1]
                    else:
                        missing_indices.append(idx)
                        missing_texts.append(doc["conteudo"])

                if missing_texts:
                    # Batch embedding para os documentos ausentes do cache (máx. 100 por lote)
                    batch_size = 100
                    for start in range(0, len(missing_texts), batch_size):
                        batch_texts = missing_texts[start:start + batch_size]
                        batch_indices = missing_indices[start:start + batch_size]
                        resp_docs = client.models.embed_content(
                            model=model_name,
                            contents=batch_texts,
                        )
                        for pos, emb_obj in enumerate(resp_docs.embeddings):
                            idx = batch_indices[pos]
                            vec = list(emb_obj.values)
                            doc_vectors[idx] = vec
                            content_hash = hashlib.sha256(
                                f"{model_name}:{docs[idx]['conteudo']}".encode("utf-8")
                            ).hexdigest()
                            cls._embedding_cache[docs[idx]["doc_id"]] = (content_hash, vec)

                # Embedding da pergunta
                resp_query = client.models.embed_content(
                    model=model_name,
                    contents=pergunta,
                )
                query_vec = list(resp_query.embeddings[0].values)

                if all(v is not None for v in doc_vectors):
                    return query_vec, [v for v in doc_vectors if v is not None], model_name
            except Exception as exc:
                logger.warning("Embedding Gemini (%s) falhou: %s", model_name, exc)
                if _is_invalid_api_key_error(exc):
                    break
                continue

        return None

    @classmethod
    def _gerar_embeddings_locais(
        cls,
        pergunta: str,
        docs: List[Dict[str, Any]],
    ) -> Tuple[List[float], List[List[float]]]:
        """
        Vetorizador semântico local (TF-IDF + N-gramas de caracteres + Expansão Semântica de Domínio)
        para garantir funcionamento da busca por embeddings + similaridade de cosseno mesmo offline.
        """
        def _build_features(text: str, expand_synonyms: bool) -> Counter:
            tokens = _tokenize(text, remove_stopwords=True)
            feats: Counter = Counter()
            for tok in tokens:
                feats[f"w:{tok}"] += 1.0
                if expand_synonyms and tok in SEMANTIC_SYNONYMS:
                    for syn in SEMANTIC_SYNONYMS[tok]:
                        feats[f"w:{syn}"] += 0.75
                # N-gramas de caracteres (3 e 4) para tolerar variações morfológicas e erros leves
                if len(tok) >= 4:
                    for n in (3, 4):
                        for i in range(len(tok) - n + 1):
                            feats[f"c{n}:{tok[i:i+n]}"] += 0.25
            return feats

        doc_feat_list = [_build_features(d["conteudo"], expand_synonyms=True) for d in docs]
        query_feats = _build_features(pergunta, expand_synonyms=True)

        # Vocabulário global + IDF
        vocab_df: Counter = Counter()
        for feats in doc_feat_list:
            for term in feats.keys():
                vocab_df[term] += 1
        for term in query_feats.keys():
            if term not in vocab_df:
                vocab_df[term] = 0

        vocab = sorted(vocab_df.keys())
        n_docs = max(len(docs), 1)
        idf = {
            term: math.log((n_docs + 1) / (vocab_df[term] + 1)) + 1.0
            for term in vocab
        }

        def _to_vector(feats: Counter) -> List[float]:
            vec = [feats.get(term, 0.0) * idf[term] for term in vocab]
            norm = math.sqrt(sum(v * v for v in vec))
            if norm > 0:
                vec = [v / norm for v in vec]
            return vec

        query_vec = _to_vector(query_feats)
        doc_vecs = [_to_vector(df) for df in doc_feat_list]
        return query_vec, doc_vecs

    @classmethod
    def buscar_rag_embeddings(
        cls,
        pergunta: str,
        docs: List[Dict[str, Any]],
        api_key: Optional[str] = None,
        top_k: int = 6,
    ) -> Dict[str, Any]:
        """
        Executa recuperação semântica vetorial utilizando Embeddings + Similaridade de Cosseno.
        Prioriza Google Gemini Embeddings quando há chave configurada e usa vetorizador
        semântico local como fallback resiliente.
        """
        t0 = time.perf_counter()
        motor_embedding = "Vetorização Semântica Local (TF-IDF + Sinônimos Agrícolas)"
        aviso_embedding = None

        query_vec: List[float] = []
        doc_vecs: List[List[float]] = []

        effective_key = (api_key or os.environ.get("GEMINI_API_KEY") or "").strip()
        usou_gemini_emb = False

        if effective_key:
            res_gemini = cls._gerar_embeddings_gemini(pergunta, docs, effective_key)
            if res_gemini is not None:
                query_vec, doc_vecs, model_name = res_gemini
                motor_embedding = f"Google Gemini Embeddings ({model_name})"
                usou_gemini_emb = True
            else:
                aviso_embedding = (
                    "API Gemini Embeddings indisponível para a chave atual; "
                    "utilizado vetorizador semântico local por cosseno."
                )

        if not usou_gemini_emb:
            query_vec, doc_vecs = cls._gerar_embeddings_locais(pergunta, docs)

        scored_docs: List[Dict[str, Any]] = []
        for idx, doc in enumerate(docs):
            sim = _cosine_similarity(query_vec, doc_vecs[idx])
            scored_docs.append({
                **doc,
                "score": round(sim, 4),
            })

        scored_docs.sort(key=lambda d: (-d["score"], d["doc_id"]))
        # Mantém os top_k com similaridade positiva; se todos forem zero, inclui resumo
        positivos = [d for d in scored_docs if d["score"] > 0][:top_k]
        recuperados = positivos if positivos else scored_docs[:min(3, len(scored_docs))]

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        return {
            "metodo": "RAG Embeddings (Busca Semântica Vetorial)",
            "motor_embedding": motor_embedding,
            "dimensao_vetor": len(query_vec),
            "aviso_embedding": aviso_embedding,
            "documentos_recuperados": recuperados,
            "tempo_busca_ms": elapsed_ms,
        }

    # =========================================================================
    # ELABORAÇÃO DA RESPOSTA COM LLM (GEMINI + FALLBACK ESTRUTURADO)
    # =========================================================================
    @classmethod
    def gerar_resposta_llm(
        cls,
        pergunta: str,
        documentos_recuperados: List[Dict[str, Any]],
        tipo_rag: str,
        api_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Envia a pergunta do usuário + contexto recuperado do banco de dados para a LLM
        elaborar a resposta final. Possui fallback local inteligente caso não haja chave
        da API Gemini válida.
        """
        contexto_texto = "\n".join(
            f"- [{d['doc_id']} | Tabela: {d['tabela']} | Score: {d['score']}] {d['conteudo']}"
            for d in documentos_recuperados
        )

        system_prompt = (
            "Você é o Agente Inteligente de Consulta Financeira do Sistema de Controle Financeiro Rural (UniRV). "
            "Sua tarefa é responder à pergunta do usuário com base EXCLUSIVAMENTE nos registros recuperados do Banco de Dados abaixo. "
            "Seja claro, objetivo, cite os IDs, nomes, notas fiscais e valores em Reais (R$) exatamente como constam nos dados. "
            "Se a informação não estiver presente no contexto recuperado, informe educadamente que não foi encontrada."
        )

        user_prompt = (
            f"Método de Recuperação: {tipo_rag}\n\n"
            f"Contexto Recuperado do Banco de Dados:\n{contexto_texto}\n\n"
            f"Pergunta do Usuário: {pergunta}\n\n"
            "Elabore uma resposta clara, bem estruturada em português:"
        )

        effective_key = (api_key or os.environ.get("GEMINI_API_KEY") or "").strip()
        if effective_key:
            try:
                from google import genai
                from google.genai import types

                client = genai.Client(api_key=effective_key)
                for model_name in (
                    "gemini-3.5-flash-lite",
                    "gemini-flash-lite-latest",
                    "gemini-3.5-flash",
                    "gemini-2.5-flash",
                ):
                    try:
                        resp = client.models.generate_content(
                            model=model_name,
                            contents=user_prompt,
                            config=types.GenerateContentConfig(
                                system_instruction=system_prompt,
                                temperature=0.2,
                            ),
                        )
                        texto = (resp.text or "").strip()
                        if texto:
                            return {
                                "resposta": texto,
                                "llm_modo": f"Google Gemini LLM ({model_name})",
                                "usou_gemini_cloud": True,
                            }
                    except Exception as model_err:
                        logger.warning("LLM %s falhou na consulta RAG: %s", model_name, model_err)
                        if _is_invalid_api_key_error(model_err):
                            break
                        continue
            except Exception as exc:
                logger.warning("Falha ao chamar Gemini LLM no RAG: %s", exc)

        # Fallback local inteligente que sintetiza uma resposta natural a partir do contexto recuperado
        resposta_local = cls._sintetizar_resposta_local(pergunta, documentos_recuperados, tipo_rag)
        return {
            "resposta": resposta_local,
            "llm_modo": "Agente LLM Local (Modo Resiliente / Sem Chave Gemini Cloud)",
            "usou_gemini_cloud": False,
        }

    @classmethod
    def _sintetizar_resposta_local(
        cls,
        pergunta: str,
        docs: List[Dict[str, Any]],
        tipo_rag: str,
    ) -> str:
        """Gera uma resposta estruturada e legível usando apenas os documentos recuperados."""
        if not docs:
            return (
                "Não foram encontrados registros relevantes no banco de dados para responder à sua pergunta."
            )

        linhas = [
            f"Com base na busca via **{tipo_rag}**, foram identificados **{len(docs)} registro(s)** relevantes no banco de dados para responder à pergunta *\"{pergunta}\"*:\n"
        ]

        por_tabela: Dict[str, List[Dict[str, Any]]] = {}
        for d in docs:
            por_tabela.setdefault(d["tabela"], []).append(d)

        for tabela, itens in por_tabela.items():
            linhas.append(f"**{tabela}:**")
            for item in itens:
                linhas.append(f"• {item['conteudo']} (Relevância: {item['score']})")
            linhas.append("")

        linhas.append(
            "Resumo gerado automaticamente a partir dos dados reais persistidos no sistema."
        )
        return "\n".join(linhas).strip()

    # =========================================================================
    # ORQUESTRADOR DA CONSULTA RAG (SIMPLES, EMBEDDINGS OU AMBOS)
    # =========================================================================
    @classmethod
    def consultar(
        cls,
        pergunta: str,
        modo: str = "ambos",
        api_key: Optional[str] = None,
        top_k: int = 6,
    ) -> Dict[str, Any]:
        """
        Executa a consulta RAG solicitada ('simples', 'embeddings' ou 'ambos')
        retornando os documentos recuperados e o retorno elaborado com LLM.
        """
        pergunta_limpa = (pergunta or "").strip()
        if not pergunta_limpa:
            raise ValueError("Digite uma pergunta referente ao banco de dados.")

        docs = cls.build_database_documents()
        resultado: Dict[str, Any] = {
            "pergunta": pergunta_limpa,
            "modo": modo,
            "total_documentos_indexados": len(docs),
        }

        rag_simples = None
        rag_emb = None

        if modo in ("simples", "ambos"):
            rag_simples = cls.buscar_rag_simples(pergunta_limpa, docs, top_k=top_k)

        if modo in ("embeddings", "ambos"):
            rag_emb = cls.buscar_rag_embeddings(
                pergunta_limpa, docs, api_key=api_key, top_k=top_k
            )

        if rag_simples is not None and rag_emb is not None:
            # Executa as duas elaborações LLM em paralelo para reduzir latência em serverless
            with ThreadPoolExecutor(max_workers=2) as executor:
                fut_simples = executor.submit(
                    cls.gerar_resposta_llm,
                    pergunta_limpa,
                    rag_simples["documentos_recuperados"],
                    "RAG Simples (Busca Lexical)",
                    api_key,
                )
                fut_emb = executor.submit(
                    cls.gerar_resposta_llm,
                    pergunta_limpa,
                    rag_emb["documentos_recuperados"],
                    "RAG Embeddings (Busca Semântica Vetorial)",
                    api_key,
                )
                llm_simples = fut_simples.result()
                llm_emb = fut_emb.result()
            resultado["rag_simples"] = {**rag_simples, **llm_simples}
            resultado["rag_embeddings"] = {**rag_emb, **llm_emb}
        elif rag_simples is not None:
            llm_simples = cls.gerar_resposta_llm(
                pergunta_limpa,
                rag_simples["documentos_recuperados"],
                tipo_rag="RAG Simples (Busca Lexical)",
                api_key=api_key,
            )
            resultado["rag_simples"] = {**rag_simples, **llm_simples}
        elif rag_emb is not None:
            llm_emb = cls.gerar_resposta_llm(
                pergunta_limpa,
                rag_emb["documentos_recuperados"],
                tipo_rag="RAG Embeddings (Busca Semântica Vetorial)",
                api_key=api_key,
            )
            resultado["rag_embeddings"] = {**rag_emb, **llm_emb}

        return resultado
