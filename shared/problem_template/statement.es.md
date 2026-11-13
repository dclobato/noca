Presenta aquí el contexto del problema en, como máximo, tres frases cortas. Las ciudades suelen llamarse Nlogonia o Nloglandia; las personas, Alicia, Bernardo, Carla…

Justo después, describe la **tarea formal**: qué se debe calcular, de forma exacta y directa. Define cada término nuevo la primera vez que aparezca.

Los diagramas ayudan a ilustrar el problema. Escríbelos en un bloque de código marcado con `mermaid` o con `dot` (Graphviz):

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

Las tablas usan la sintaxis de Markdown. Las directivas `::: table-border` (`on` u `off`) y `::: table-align` (`left`, `center` o `right`), escritas justo antes de la tabla, controlan el borde y la alineación:

::: table-border on
::: table-align center

| Ciudad     | Población      |
| ---------- | -------------- |
| Nlogonia   | $10^6$         |
| Nloglandia | $2 \cdot 10^5$ |

#### Entrada

Describe el orden y el formato de los datos de entrada, línea por línea. Escribe las variables en LaTeX ($N$, $K_1$, …) y, siempre que sea posible, indica el límite junto a su primera mención. Por ejemplo: "La primera línea contiene un entero $N$ ($1 \le N \le 10^5$)." Si la entrada tiene varios casos o termina en el fin de archivo (*EOF*), dilo aquí.

#### Salida

Describe exactamente qué se debe imprimir: orden, separadores, saltos de línea y número de decimales. Si hay más de una respuesta correcta, indica el criterio de desempate o que se aceptará cualquier respuesta válida. No pongas ejemplos aquí: provienen de los casos de prueba marcados como ejemplo, y la explicación de cada uno va en el propio caso de prueba.

#### Restricciones

Enumera los límites que no cupieron en la sección de entrada (por ejemplo, "$0 \le A_i \le 10^9$") y las garantías sobre los datos (por ejemplo, "el grafo es conexo"). No hace falta decir que los casos de prueba respetan las restricciones: eso siempre es así.
