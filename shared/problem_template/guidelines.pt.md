#### Diretrizes para Elaboração de Enunciados

A redação de problemas para o Arena/Contest deve assegurar que o desafio da competição resida exclusivamente na modelagem algorítmica e na implementação, eliminando falhas de interpretação textual. Os autores e juízes devem seguir rigorosamente as normas estruturais e estilísticas descritas abaixo.

##### 1. Separação entre Narrativa e Formalização

O contexto narrativo ("lenda") tem como única finalidade introduzir o cenário e deve ser estritamente separado da especificação técnica. Limite a narrativa a, no máximo, três frases curtas ou isole-a em um parágrafo introdutório distinto. É expressamente desaconselhável ocultar restrições críticas no interior de narrativas extensas — como longas histórias de ficção para descrever um problema clássico de caminho mínimo —, pois tal prática compromete a compreensão da questão. Imediatamente após a contextualização, apresente a **Tarefa Formal**, contendo uma definição matemática exata e sem rodeios do objetivo computacional.

##### 2. Clareza e Simplicidade Linguística

Os enunciados devem priorizar a acessibilidade lexical. Utilize a voz ativa, sentenças curtas e estruturas gramaticais diretas. Evite o uso de expressões idiomáticas, metáforas complexas, regionalismos ou vocabulário arcaico que possam induzir competidores (nativos ou não) ao erro.

##### 3. Rigor Matemático e Eliminação de Ambiguidades

O texto deve ser autocontido e matematicamente inequívoco. Os autores devem observar as seguintes recomendações:

* **Definição de Termos:** Qualquer conceito ou propriedade introduzida no texto (como a classificação de um "array válido" ou "legal") deve ser formalmente definida no momento de sua primeira menção.
* **Critérios de Desempate:** Sempre que múltiplas soluções ótimas forem possíveis, o enunciado deve estabelecer regras explícitas de desempate ou declarar expressamente que qualquer resposta válida será aceita.
* **Convenções de Indexação:** Especifique se a indexação inicia em $0$ ou $1$ sempre que essa distinção afetar a interpretação do problema (recomenda-se a indexação baseada em $1$, devidamente refletida nos casos de teste).
* **Propriedades de Grafos:** Em problemas envolvendo teoria dos grafos, declare se o grafo é direcionado ou não direcionado, ponderado ou não ponderado, bem como informe a possibilidade de ocorrência de arestas múltiplas (multigrafos) e laços (*self-loops*).

##### 4. Especificação de Dados, Limites e Exemplos

A seção técnica do problema deve fornecer todos os parâmetros necessários para a implementação segura da solução:

* **Formato de Entrada e Saída:** Detalhe rigorosamente a ordem dos dados, os tipos envolvidos, as dimensões de vetores e matrizes, as regras de quebra de linha e o comportamento esperado para o fim de arquivo (*EOF*).
* **Restrições e Recursos:** Apresente os limites superiores e inferiores de todas as variáveis de entrada (como $N$ e $M$), além de quaisquer garantias estruturais dos dados (por exemplo, se o grafo é garantidamente conexo). Os limites de tempo de execução e de consumo de memória devem estar claramente visíveis.
* **Casos de Exemplo:** Forneça no mínimo dois a três pares representativos de entrada e saída. Casos de borda ou cenários cuja lógica não seja imediatamente trivial devem ser acompanhados de notas explicativas breves que validem a compreensão das regras estabelecidas.
