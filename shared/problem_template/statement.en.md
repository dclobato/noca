Introduce the problem's setting here in at most three short sentences. Cities are usually called Nlogonia or Nlogland; people, Alice, Bob, Carol…

Right after that, describe the **formal task**: exactly what must be computed, stated directly. Define every new term the first time it appears.

Diagrams help illustrate the problem. Write them in a code block tagged `mermaid` or `dot` (Graphviz):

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

Tables use Markdown syntax. The `::: table-border` (`on` or `off`) and `::: table-align` (`left`, `center` or `right`) directives, written right before the table, control its border and alignment:

::: table-border on
::: table-align center

| City     | Population     |
| -------- | -------------- |
| Nlogonia | $10^6$         |
| Nlogland | $2 \cdot 10^5$ |

#### Input

Describe the order and format of the input data, line by line. Write variables in LaTeX ($N$, $K_1$, …) and, whenever possible, give each bound at its first mention. For example: "The first line contains an integer $N$ ($1 \le N \le 10^5$)." If the input holds several cases or ends at end of file (*EOF*), say so here.

#### Output

Describe exactly what must be printed: order, separators, line breaks and number of decimal places. If more than one answer is correct, state the tie-breaking rule or that any valid answer is accepted. Do not put examples here: they come from the test cases marked as samples, and each sample's explanation belongs to the test case itself.

#### Constraints

List the bounds that did not fit in the input section (for example, "$0 \le A_i \le 10^9$") and any guarantees about the data (for example, "the graph is connected"). There is no need to say that the test cases respect the constraints: that is always true.
