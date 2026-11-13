#### Guidelines for Writing Problem Statements

Problems for the Arena/Contest must be written so that the challenge lies entirely in algorithmic modeling and implementation, with no room for misreading the text. Authors and judges must strictly follow the structural and stylistic rules below.

##### 1. Separate the Story from the Formal Specification

The narrative context (the "legend") exists only to introduce the setting and must be kept strictly apart from the technical specification. Limit the story to at most three short sentences, or isolate it in a separate introductory paragraph. Do not hide critical constraints inside long narratives — such as a lengthy piece of fiction describing a classic shortest-path problem — because that harms comprehension. Immediately after the context, present the **Formal Task**: an exact, direct mathematical definition of the computational goal.

##### 2. Clear and Simple Language

Statements must favor accessible vocabulary. Use the active voice, short sentences and direct grammatical structures. Avoid idioms, complex metaphors, regionalisms or archaic vocabulary that could mislead contestants, native speakers or not.

##### 3. Mathematical Rigor and No Ambiguity

The text must be self-contained and mathematically unambiguous. Authors should follow these recommendations:

* **Definition of Terms:** Any concept or property introduced in the text (such as what makes an array "valid" or "good") must be formally defined at its first mention.
* **Tie-Breaking Rules:** Whenever several optimal solutions are possible, the statement must give explicit tie-breaking rules or state that any valid answer is accepted.
* **Indexing Conventions:** State whether indexing starts at $0$ or $1$ whenever the difference affects how the problem is read (1-based indexing is recommended, and the test cases must reflect it).
* **Graph Properties:** In graph problems, state whether the graph is directed or undirected, weighted or unweighted, and whether multiple edges (multigraphs) and self-loops may occur.

##### 4. Data, Limits and Examples

The technical part of the problem must provide every parameter needed for a safe implementation:

* **Input and Output Format:** Describe precisely the order of the data, the types involved, the sizes of arrays and matrices, the line-break rules and the expected behavior at end of file (*EOF*).
* **Constraints and Resources:** Give the lower and upper bounds of every input variable (such as $N$ and $M$), plus any structural guarantees about the data (for example, that the graph is connected). Time and memory limits must be clearly visible.
* **Sample Cases:** Provide at least two or three representative input/output pairs. Edge cases, or cases whose logic is not immediately obvious, should come with short explanatory notes that confirm the reader understood the rules.
