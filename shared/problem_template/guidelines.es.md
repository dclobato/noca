#### Directrices para la Redacción de Enunciados

La redacción de problemas para Arena/Contest debe asegurar que el desafío de la competencia resida exclusivamente en el modelado algorítmico y en la implementación, sin dejar lugar a errores de interpretación del texto. Autores y jueces deben seguir rigurosamente las normas estructurales y de estilo descritas a continuación.

##### 1. Separación entre Narrativa y Formalización

El contexto narrativo (la "leyenda") tiene como única finalidad presentar el escenario y debe estar estrictamente separado de la especificación técnica. Limita la narrativa a un máximo de tres frases cortas o aíslala en un párrafo introductorio distinto. Se desaconseja expresamente ocultar restricciones críticas dentro de narrativas extensas —como una larga historia de ficción para describir un problema clásico de camino mínimo—, porque eso perjudica la comprensión. Inmediatamente después del contexto, presenta la **Tarea Formal**, con una definición matemática exacta y directa del objetivo computacional.

##### 2. Claridad y Sencillez Lingüística

Los enunciados deben priorizar un vocabulario accesible. Usa la voz activa, oraciones cortas y estructuras gramaticales directas. Evita expresiones idiomáticas, metáforas complejas, regionalismos o vocabulario arcaico que puedan inducir a error a los competidores, sean hablantes nativos o no.

##### 3. Rigor Matemático y Eliminación de Ambigüedades

El texto debe ser autocontenido y matemáticamente inequívoco. Los autores deben observar las siguientes recomendaciones:

* **Definición de Términos:** Todo concepto o propiedad introducido en el texto (como lo que hace que un arreglo sea "válido" o "bueno") debe definirse formalmente en su primera mención.
* **Criterios de Desempate:** Siempre que sean posibles varias soluciones óptimas, el enunciado debe establecer reglas explícitas de desempate o declarar expresamente que se aceptará cualquier respuesta válida.
* **Convenciones de Indexación:** Indica si la indexación comienza en $0$ o en $1$ siempre que esa diferencia afecte la interpretación del problema (se recomienda la indexación desde $1$, reflejada en los casos de prueba).
* **Propiedades de Grafos:** En problemas de teoría de grafos, indica si el grafo es dirigido o no dirigido, ponderado o no ponderado, y si puede haber aristas múltiples (multigrafos) y lazos (*self-loops*).

##### 4. Especificación de Datos, Límites y Ejemplos

La sección técnica del problema debe proporcionar todos los parámetros necesarios para una implementación segura de la solución:

* **Formato de Entrada y Salida:** Detalla con rigor el orden de los datos, los tipos involucrados, las dimensiones de vectores y matrices, las reglas de salto de línea y el comportamiento esperado al llegar al fin de archivo (*EOF*).
* **Restricciones y Recursos:** Presenta los límites inferiores y superiores de todas las variables de entrada (como $N$ y $M$), además de cualquier garantía estructural de los datos (por ejemplo, que el grafo es conexo). Los límites de tiempo de ejecución y de memoria deben estar claramente visibles.
* **Casos de Ejemplo:** Proporciona al menos dos o tres pares representativos de entrada y salida. Los casos borde, o aquellos cuya lógica no sea inmediatamente evidente, deben ir acompañados de notas explicativas breves que confirmen la comprensión de las reglas.
