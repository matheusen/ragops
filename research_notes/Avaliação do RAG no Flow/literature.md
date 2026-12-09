# Literatura e práticas atuais de RAG

## Quão avançada é a base de recuperação textual?

### Takeaway
Busca híbrida mais reranking continua sendo uma base competitiva. O ganho mensurável vem de melhorar modelos, estrutura do contexto e política de execução para o corpus, em vez de simplesmente aumentar o número de etapas.

### Cited Findings
- Em T²-RAGBench (texto e tabelas financeiras, 23.088 questões e 7.318 documentos), híbrido + reranker neural obteve Recall@5 0,816, contra 0,695 no híbrido RRF, e MRR@3 0,605. BM25 foi melhor que o modelo denso isolado. HyDE/multi-query e recuperação adaptativa trouxeram pouco ganho para perguntas numéricas precisas, enquanto contextualizar trechos ajudou. Preprint de abril de 2026, resultado com corpus/modelos do experimento. [Akarsu et al. 2026](https://arxiv.org/abs/2604.01733) · [Tabela do experimento](https://arxiv.org/html/2604.01733v1)
- Em sete coleções BEIR, fusão pode melhorar a média e ainda rebaixar resultados relevantes em consultas individuais. Na comparação principal do estudo, a melhor interpolação ficou abaixo da alternativa densa isolada para 8–21% das consultas, com magnitude dependente da coleção e do equilíbrio lexical/denso. O cross-encoder recuperou parte da perda apenas quando confiável. [The Fusion Tax, IEEE Access 2026](https://arxiv.org/abs/2610.30612)
- BGE-M3 foi publicado em 2024, é multilíngue e oferece capacidades densa, esparsa aprendida e multivetor no modelo original. Usar o endpoint de embeddings densos do Ollama não produz automaticamente as outras representações. O projeto cria seu vetor esparso separadamente em `knowledge/qdrant_backend.py` (função `_build_sparse_vector`). Qwen3-Embedding e Qwen3-Reranker oferecem alternativas abertas de 0,6B/4B/8B com resultados multilíngues reportados pelos próprios autores. [BGE-M3](https://arxiv.org/abs/2402.03216) · [Qwen3 Embedding](https://arxiv.org/abs/2506.05176)
- Em vários benchmarks de perguntas sobre documentos longos, DOS RAG, que mantém a ordem original de passagens, igualou ou superou ReadAgent e RAPTOR em avaliação controlada com diferentes orçamentos de tokens. Preservar estrutura e maximizar cobertura são baselines fortes. [Stronger Baselines, EMNLP 2025](https://aclanthology.org/2025.emnlp-main.1656/)
- MTEB-PT avaliou 17 modelos em 14 datasets, com tarefas de similaridade, classificação, recuperação e reranking. Os rankings multilíngues não predizem de modo confiável o desempenho específico em português entre famílias de tarefas. Os resultados reforçam medir PT e consultas PT→EN no corpus do produto como casos separados. [MTEB-PT, BRACIS 2026](https://arxiv.org/abs/2607.04071)
- Uma avaliação de 150 perguntas do FinanceBench decompõe falhas em descoberta do documento, página e trecho e reporta ganho de um recuperador especializado em páginas intermediárias. A evidência é de um domínio específico. [Decomposing Retrieval Failures, 2026](https://arxiv.org/abs/2602.17981)

### Inferences
- Manter BGE-M3 como referência local e comparar um reranker multilíngue de tamanho compatível com a máquina primeiro. O repo menciona MS MARCO MiniLM em `infra/rerank.py:7` e `knowledge/retrieval.py:385`; modelos treinados em inglês merecem comparação PT/EN, especialmente perguntas PT sobre publicações EN. Uma troca apenas de reranker evita reindexação. Outro encoder exige índice separado ou reindexação consistente com o modelo utilizado para consultar.
- Testar, com o mesmo gerador e cortes de tokens, lexical, denso, híbrido, híbrido + rerank; variar k, pesos e custo. Dados técnicos pedem nomes, versões, símbolos, números e fontes em páginas exatas, então preservar texto literal e metadados estruturais. Comparar seleção de trecho a expansão de seção ou página e manutenção da ordem original.

### Gaps
- Nenhum dos benchmarks externos estabelece que determinada alternativa ganha nos PDFs de guitarra/tab ou nos tickets Jira deste app. Não classificar por idade do método ou leaderboard isolado.

## Onde está a fronteira em recuperação adaptativa, grafos e documentos visuais?

### Takeaway
Busca iterativa guiada por cobertura, grafos seletivos e recuperação visual de páginas são caminhos avançados e complementares a um bom caminho textual. Cada um atende uma classe diferente de perguntas.

### Cited Findings
- A-RAG (preprint 2026) dá ao modelo ferramentas explícitas de busca lexical, busca semântica e leitura de trecho, em granularidades diferentes. Os autores relatam ganho em QA de domínio aberto com volume de tokens recuperados comparável ou menor. Isso não implica menor latência total nem ganho universal. [A-RAG](https://arxiv.org/abs/2602.03442)
- RAGCap-Bench avalia capacidades intermediárias e falhas de agente, com associação a desempenho final. BRIGHT-Pro (preprint) anota múltiplos aspectos de evidência por pergunta e compara recuperação estática e guiada por agente. Busca iterativa busca evidência complementar, além de similaridade de tópicos. [RAGCap-Bench, AACL 2026](https://aclanthology.org/2026.aacl-long.245/) · [BRIGHT-Pro, 2026](https://arxiv.org/abs/2605.04018)
- Em LongBench-v2 MCQ com Qwen2.5-7B-Instruct, retrieval híbrido ancorado bateu o método direto guiado por planner tanto no diagnóstico geral quanto na partição de teste, 42,11% versus 36,84% em 152 perguntas inéditas nesse recorte. O diagnóstico de 503 perguntas era parcialmente transdutivo, ponto informado pelos autores. [Controlled Study, 2026](https://aclanthology.org/2026.insights-1.11/)
- CRAG original usa avaliador de recuperação para acionar ações corretivas, inclui busca web como extensão e filtragem/decomposição. Self-RAG é modelo treinado para decidir quando buscar e criticar com tokens de reflexão. Fallback local baseado em heurística, memória de execução e prompting são variantes inspiradas, sem reproduzir integralmente esses trabalhos. [CRAG](https://arxiv.org/abs/2401.15884) · [Self-RAG, ICLR 2024](https://arxiv.org/abs/2310.11511)
- Uma avaliação sistemática (v4, novembro de 2026) observa forças e custos distintos entre GraphRAG e RAG textual sob protocolo unificado e estuda estratégias de combinar e selecionar executores. HippoRAG 2 usa recuperação de conceitos/passagens e Personalized PageRank, com ganhos de associação reportados em seus benchmarks. Um banco Neo4j e um modo temporal não garantem resolver associação entre saltos, proveniência ou seleção de datas. [RAG vs. GraphRAG, v4](https://arxiv.org/abs/2502.11371v4) · [HippoRAG 2, ICML 2025](https://proceedings.mlr.press/v267/gutierrez25a.html)
- ViDoRe V3 usa cerca de 26 mil páginas visuais, 3.099 perguntas validadas e seis línguas. No benchmark, recuperadores visuais e interação tardia melhoram a recuperação, e contextos visuais ou híbridos melhoram geração. Ainda houve dificuldades em conteúdo não textual e atribuição visual detalhada. ColPali indexa imagens de página por embeddings multivetor, enquanto Qwen3-VL-Embedding/Reranker e Nemotron ColEmbed v2 são candidatos publicados em 2026. [ViDoRe V3, ACL 2026](https://aclanthology.org/2026.acl-long.755/) · [ColPali, ICLR 2025](https://arxiv.org/abs/2407.01449) · [Qwen3-VL, 2026](https://arxiv.org/abs/2601.04720) · [Nemotron ColEmbed V2, 2026](https://arxiv.org/abs/2602.03992)

### Inferences
- Para o modo comparativo, decompor em subquestões, recuperar/ler evidência por subquestão e decidir repetir com orçamento fixo (por exemplo, 2–3 rodadas e limites de tempo/tokens). Medir buscas extras, cobertura e latência p95. Reutilizar o fluxo direto para perguntas factuais e exatas. A integração de Claude/Codex como gerador de uma única resposta não torna a recuperação agêntica.
- Em Jira, grafo é candidato para relações entre issues, releases, dependências e regressões. Em artigos, relações entre métodos/datasets/citações e versões. Só investir se perguntas de múltiplos saltos justificarem custo de extração, atualização e tempo. Datas efetivas, proveniência de arestas e filtros de acesso são requisitos quando a entidade/versão importa.
- Para artigos de tablatura, testar recuperação visual em conjunto de PDFs com diagramas de braços, figuras, fórmulas e tabelas, mantendo página e região da evidência. OCR/Layout ajuda a extrair texto; não recupera por semântica visual. Começar por fluxo de páginas suplementar com filtro de custo, e comparar com texto estruturado.

### Gaps
- Não há medição local do custo de GPU, armazenamento ou latência de um índice visual; não prometer atendimento em tempo real. O melhor método para raciocínio multisalto dependerá do corpus, do acesso a documentos e do orçamento de chamadas.

## Como medir ganho e tratar a compressão?

### Takeaway
O melhor investimento inicial é um conjunto de perguntas com evidências por página ou trecho e ablação controlada. Compressão é uma otimização de custo que precisa comprovar que preserva as citações.

### Cited Findings
- REFRAG (Meta, 2025) introduz arquitetura de decodificação que comprime trechos em representações, detecta/expande seletivamente e adapta o modelo. O ganho de até 30,85× reportado é de tempo até o primeiro token em sua configuração experimental, não redução genérica de tokens nem garantia de precisão para sumarização com outro LLM. [REFRAG](https://arxiv.org/abs/2509.01092)
- O projeto descreve “~30x menos tokens sem perda de precisão” na UI (`dashboard/components/pipeline-canvas.tsx:261`). O backend `validation/distiller.py:44`–`:160` usa instruções de reescrita em LLM auxiliar, portanto deve ser apresentado como compressão textual inspirada em REFRAG. Evidência numérica, negações e nomes podem ser usados como critérios do teste.
- RAGChecker mede recuperação e geração em nível de afirmação. GaRAGe fornece referências humanas para trechos que fundamentam respostas longas. Q-CARE (preprint 2026) avalia cobertura da consulta e verificabilidade de afirmações e relata melhor correlação com avaliadores humanos em seu benchmark. [RAGChecker, NeurIPS 2024](https://arxiv.org/abs/2408.08067) · [GaRAGe, ACL Findings 2025](https://aclanthology.org/2025.findings-acl.875/) · [Q-CARE, 2026](https://arxiv.org/abs/2608.11238)
- GEPA usa traços e feedback em linguagem natural para evoluir prompts. Seus ganhos de tarefa vêm do protocolo do artigo. Otimizar prompts é ortogonal a avaliar recall, página correta ou atribuição, e deve usar dados de avaliação separados dos de otimização. [GEPA](https://arxiv.org/abs/2507.19457)

### Inferences
- Montar 50–100 casos reais iniciais, separados por cenário Jira/artigos, idioma PT/EN e dificuldade: literal, parafraseado, cruzamento de documentos, temporal/versões, tabela/figura e sem resposta. Anotar documentos, páginas, trechos e afirmações sustentadas.
- Medir Recall@k/nDCG/MRR de recuperação, acerto de página/trecho, cobertura e precisão das citações por afirmação, correção/fidelidade, acerto na abstenção, latência p50/p95, tokens e custo de indexação/execução. Validar uma amostra por humanos se usar juiz LLM. Registrar variantes/modelos e estado real do fallback.
- Ordem prática: telemetria/benchmark e coerência dos controles do Flow, reranker multilíngue e baseline com seções, busca iterativa só nas classes que precisem, visual conforme frequência de figuras, e grafo/compressores após justificar ganhos. Ajustar ranking e reindexar apenas quando comparação demonstrar benefício.

### Gaps
- A análise da literatura não executa um experimento local de qualidade e não prova ganho de qualquer configuração concreta. Os números publicados descrevem seus próprios corpora, modelos, indexação e orçamento de recuperação.
