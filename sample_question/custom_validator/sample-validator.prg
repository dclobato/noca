//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

/*
 * Sample interactive validator for the binary-search problem.
 *
 * Standard input carries the secret test data (max value, max tries, secret)
 * followed by the contestant's output; standard output goes to the contestant.
 * The exit code is the verdict: 0 AC, 1 WA, 2 TLE, 3 RE, 4 PE.
 */

#define AC  0
#define WA  1
#define TLE 2
#define RE  3
#define PE  4

PROCEDURE Main()

   LOCAL nMaxValue, nMaxTries, nSecret, nValue
   LOCAL nIteration := 0
   LOCAL cLine

   nMaxValue := ReadSecretValue()
   nMaxTries := ReadSecretValue()
   nSecret := ReadSecretValue()

   PrintLimits()

   NocaWriteLn( nMaxValue )

   DO WHILE ( cLine := NocaReadLine() ) != NIL
      cLine := AllTrim( cLine )

      IF Left( cLine, 1 ) == "!"
         nValue := ParseInteger( SubStr( cLine, 2 ) )
         IF nValue == NIL
            Finish( RE, "Invalid data" )
         ENDIF
         IF nValue == nSecret
            Finish( AC, "" )
         ENDIF
         Finish( WA, "!" + hb_ntos( nSecret ) )
      ENDIF

      IF nIteration > nMaxTries
         Finish( TLE, "Exceeded number of allowed iterations" )
      ENDIF
      nValue := ParseInteger( cLine )
      IF nValue == NIL
         Finish( RE, "Invalid data" )
      ENDIF

      IF nSecret < nValue
         NocaWriteLn( "<" )
      ELSE
         NocaWriteLn( ">=" )
      ENDIF
      nIteration++
   ENDDO

   Finish( RE, "Unexpected flow" )

   RETURN

STATIC PROCEDURE Finish( nExitCode, cMessage )

   IF ! Empty( cMessage )
      OutErr( cMessage + hb_eol() )
   ENDIF

   ErrorLevel( nExitCode )
   QUIT

   RETURN

STATIC FUNCTION ReadSecretValue()

   LOCAL cLine := NocaReadLine()
   LOCAL nValue

   IF cLine == NIL
      Finish( RE, "Invalid secret data" )
   ENDIF
   nValue := ParseInteger( cLine )
   IF nValue == NIL
      Finish( RE, "Invalid secret data" )
   ENDIF

   RETURN nValue

/* Val() accepts trailing garbage ("12abc" -> 12), so check the shape first:
   an optional sign followed by at least one digit. */
STATIC FUNCTION ParseInteger( cText )

   LOCAL nI
   LOCAL nStart := 1

   cText := AllTrim( cText )
   IF Left( cText, 1 ) $ "+-" .AND. ! Empty( cText )
      nStart := 2
   ENDIF
   IF Len( cText ) < nStart
      RETURN NIL
   ENDIF
   FOR nI := nStart TO Len( cText )
      IF ! IsDigit( SubStr( cText, nI, 1 ) )
         RETURN NIL
      ENDIF
   NEXT

   RETURN Val( cText )

STATIC FUNCTION EnvNumber( cName )

   LOCAL cValue := GetEnv( cName )

   RETURN iif( Empty( cValue ), "null", cValue )

STATIC PROCEDURE PrintLimits()

   LOCAL cLanguage := GetEnv( "USER_LANGUAGE" )

   cLanguage := iif( Empty( cLanguage ), "null", '"' + cLanguage + '"' )

   OutErr( "{" + ;
      '"problem_time_limit": ' + EnvNumber( "PROBLEM_TIME_LIMIT" ) + ", " + ;
      '"problem_output_limit": ' + EnvNumber( "PROBLEM_OUTPUT_LIMIT" ) + ", " + ;
      '"problem_memory_limit": ' + EnvNumber( "PROBLEM_MEMORY_LIMIT" ) + ", " + ;
      '"problem_pid_limit": ' + EnvNumber( "PROBLEM_PID_LIMIT" ) + ", " + ;
      '"user_language": ' + cLanguage + ;
      "}" + hb_eol() )

   RETURN
