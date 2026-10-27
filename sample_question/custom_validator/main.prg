/*
 * Interactive binary search: guess the secret number in [1, upper].
 * The validator answers "<" (secret is smaller) or ">=" after each guess,
 * and the final answer is sent as "!<number>".
 *
 * NocaWriteLn() writes straight to standard output, so every guess reaches
 * the validator immediately without an explicit flush.
 */

PROCEDURE Main()

   LOCAL nLower := 1
   LOCAL nUpper := Val( hb_defaultValue( NocaReadLine(), "" ) )
   LOCAL nGuess
   LOCAL cAnswer

   DO WHILE nLower < nUpper
      nGuess := nLower + Int( ( nUpper - nLower ) / 2 ) + 1
      NocaWriteLn( nGuess )

      cAnswer := AllTrim( hb_defaultValue( NocaReadLine(), "" ) )

      DO CASE
      CASE cAnswer == "<"
         nUpper := nGuess - 1
      CASE cAnswer == ">="
         nLower := nGuess
      OTHERWISE
         OutErr( "Invalid answer from validator: " + cAnswer + hb_eol() )
         ErrorLevel( 1 )
         QUIT
      ENDCASE
   ENDDO

   NocaWriteLn( "!" + hb_ntos( nLower ) )

   RETURN
