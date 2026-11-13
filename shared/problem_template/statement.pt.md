Apresente aqui o contexto do problema em, no máximo, três frases curtas. Cidades costumam se chamar Nlogônia ou Nloglândia; pessoas, Alice, Bernardo, Carla…

Logo depois, descreva a **tarefa formal**: o que deve ser calculado, de forma exata e sem rodeios. Defina cada termo novo na primeira vez em que ele aparecer.

Diagramas ajudam a ilustrar o problema. Escreva-os em um bloco de código marcado com `mermaid` ou com `dot` (Graphviz):

```mermaid
flowchart LR
    A((1)) --> B((2))
    B --> C((3))
```

```dot
graph {
    1 -- 2 [label="5"];
    2 -- 3 [label="2"];
    3 -- 1 [label="4"];
}
```

Tabelas usam a sintaxe do Markdown. As diretivas `::: table-border` (`on` ou `off`) e `::: table-align` (`left`, `center` ou `right`), escritas logo antes da tabela, controlam a borda e o alinhamento:

::: table-border on
::: table-align center

| Cidade     | População      |
| ---------- | -------------- |
| Nlogônia   | $10^6$         |
| Nloglândia | $2 \cdot 10^5$ |

#### Entrada

Descreva a ordem e o formato dos dados de entrada, linha por linha. Escreva as variáveis em LaTeX ($N$, $K_1$, …) e, sempre que possível, coloque o limite junto da primeira menção. Por exemplo: "A primeira linha contém um inteiro $N$ ($1 \le N \le 10^5$)." Se a entrada tiver vários casos ou terminar no fim de arquivo (*EOF*), diga isso aqui.

#### Saída

Descreva exatamente o que deve ser impresso: ordem, separadores, quebras de linha e número de casas decimais. Se houver mais de uma resposta correta, diga qual critério de desempate usar ou que qualquer resposta válida será aceita. Não coloque exemplos aqui: eles vêm dos casos de teste marcados como exemplo, e a explicação de cada um fica no próprio caso de teste.

#### Restrições

Liste os limites que não couberam na seção de entrada (por exemplo, "$0 \le A_i \le 10^9$") e as garantias sobre os dados (por exemplo, "o grafo é conexo"). Não é preciso dizer que os casos de teste respeitam as restrições: isso é sempre verdade.
