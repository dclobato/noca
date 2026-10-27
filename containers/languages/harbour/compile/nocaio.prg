/*
 * NOCA -- Next Online Contest Administrator
 * Copyright (c) 2026 The NOCA Authors (see AUTHORS)
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
 *
 * nocaio -- standard input/output helpers for Clipper (Harbour) submissions.
 *
 * Clipper's console commands do not fit a judge: ACCEPT and INPUT read the
 * keyboard through the terminal driver, so they never see piped standard
 * input, and ? writes the line break *before* its value and pads numbers.
 * These functions read standard input and write standard output directly.
 *
 * The judge links this library into every submission, so a program can call
 * the functions below without declaring or including anything. The Noca prefix
 * keeps them clear of names a contestant is likely to define.
 *
 *   NocaReadLine()     -> next line without its line break, or NIL at end of input
 *   NocaReadToken()    -> next whitespace-separated token, or NIL at end of input
 *   NocaReadNum()      -> Val() of the next token, or NIL at end of input
 *   NocaWrite( ... )   -> writes the values separated by one space
 *   NocaWriteLn( ... ) -> same as NocaWrite(), then a line break
 *
 * Output is written straight to the file descriptor, never buffered, so it
 * needs no flush and stays in order with OutStd() and OutErr(). Input is read
 * in blocks, but a read returns whatever the pipe already holds, so an
 * interactive exchange never waits for data the other side has not sent.
 */

#include "error.ch"

#define NOCA_CHUNK  65536
#define NOCA_STDIN  0
#define NOCA_STDOUT 1
#define NOCA_STDERR 2

/* Every whitespace byte, and a same-length run of spaces to map them onto. */
#define NOCA_WS     ( Chr( 9 ) + Chr( 10 ) + Chr( 11 ) + Chr( 12 ) + Chr( 13 ) )
#define NOCA_WS_SP  "     "

/* s_cBuf holds the current block of input, unread from s_nPos on. s_cNorm is
   the same block with all whitespace mapped to spaces, so a token boundary is
   one hb_At() call in C instead of a per-character loop in the VM.

   A refill replaces the block rather than appending to it, so each input byte
   is copied, normalized and searched once. A line or token that spans blocks
   is collected piece by piece in a local; Harbour grows a string in place on
   +=, so even a line of many MiB costs linear time. */
STATIC s_cBuf := ""
STATIC s_cNorm := ""
STATIC s_nPos := 1
STATIC s_lEof := .F.

/* Harbour's default error handler shows each fatal error through Alert(). With
   no terminal that prints the message to standard output, where it would reach
   the checker or an interactive validator. This handler applies the same rules
   but reports only on standard error. A program may still install its own. */
INIT PROCEDURE NocaInit()

   ErrorBlock( {| oError | NocaDefError( oError ) } )

   RETURN

/* Replaces the buffer with the next block of standard input; .F. at end of input. */
STATIC FUNCTION NocaFill()

   LOCAL cChunk
   LOCAL nRead

   IF s_lEof
      RETURN .F.
   ENDIF

   cChunk := Space( NOCA_CHUNK )
   nRead := FRead( NOCA_STDIN, @cChunk, NOCA_CHUNK )
   IF nRead <= 0
      s_lEof := .T.
      s_cBuf := ""
      s_cNorm := ""
      s_nPos := 1
      RETURN .F.
   ENDIF

   s_cBuf := iif( nRead == NOCA_CHUNK, cChunk, Left( cChunk, nRead ) )
   s_cNorm := hb_StrReplace( s_cBuf, NOCA_WS, NOCA_WS_SP )
   s_nPos := 1

   RETURN .T.

/* Returns the next line without its line break, or NIL at end of input. */
FUNCTION NocaReadLine()

   LOCAL nEol
   LOCAL cLine := ""
   LOCAL lAny := .F.

   DO WHILE ( nEol := hb_At( Chr( 10 ), s_cBuf, s_nPos ) ) == 0
      IF s_nPos <= Len( s_cBuf )
         cLine += SubStr( s_cBuf, s_nPos )
         lAny := .T.
      ENDIF
      IF ! NocaFill()
         /* A last line without a line break still counts; nothing left is NIL. */
         RETURN iif( lAny, NocaStripCr( cLine ), NIL )
      ENDIF
   ENDDO

   cLine += SubStr( s_cBuf, s_nPos, nEol - s_nPos )
   s_nPos := nEol + 1

   RETURN NocaStripCr( cLine )

/* Returns the next whitespace-separated token, or NIL at end of input. */
FUNCTION NocaReadToken()

   LOCAL cWindow
   LOCAL nSkip
   LOCAL nEnd
   LOCAL cToken := ""

   /* Skip separators up to 256 bytes per C call, so a long run of blank space
      costs no per-character VM loop and a single separator costs no long copy. */
   DO WHILE .T.
      IF s_nPos > Len( s_cBuf ) .AND. ! NocaFill()
         RETURN NIL
      ENDIF
      cWindow := SubStr( s_cNorm, s_nPos, 256 )
      nSkip := Len( cWindow ) - Len( LTrim( cWindow ) )
      s_nPos += nSkip
      IF nSkip < Len( cWindow )
         EXIT
      ENDIF
   ENDDO

   DO WHILE ( nEnd := hb_At( " ", s_cNorm, s_nPos ) ) == 0
      cToken += SubStr( s_cBuf, s_nPos )
      IF ! NocaFill()
         RETURN cToken
      ENDIF
   ENDDO

   cToken += SubStr( s_cBuf, s_nPos, nEnd - s_nPos )
   s_nPos := nEnd

   RETURN cToken

/* Returns Val() of the next token, or NIL at end of input. */
FUNCTION NocaReadNum()

   LOCAL cToken := NocaReadToken()

   IF cToken == NIL
      RETURN NIL
   ENDIF

   RETURN Val( cToken )

/* Writes the values separated by one space, with no line break. */
FUNCTION NocaWrite( ... )

   FWrite( NOCA_STDOUT, NocaJoin( hb_AParams() ) )

   RETURN NIL

/* Writes the values separated by one space, then a line break. */
FUNCTION NocaWriteLn( ... )

   FWrite( NOCA_STDOUT, NocaJoin( hb_AParams() ) + Chr( 10 ) )

   RETURN NIL

STATIC FUNCTION NocaJoin( aValues )

   LOCAL cOut := ""
   LOCAL nI

   FOR nI := 1 TO Len( aValues )
      IF nI > 1
         cOut += " "
      ENDIF
      /* Numbers print without the padding that Str() and ? add. */
      IF HB_ISNUMERIC( aValues[ nI ] )
         cOut += hb_ntos( aValues[ nI ] )
      ELSE
         cOut += hb_ValToStr( aValues[ nI ] )
      ENDIF
   NEXT

   RETURN cOut

/* Harbour's DefError() (src/rtl/errsys.prg) as it behaves with no terminal,
   where Alert() always answers "Quit", minus the Alert() itself. */
STATIC FUNCTION NocaDefError( oError )

   LOCAL cMessage
   LOCAL n

   IF oError:genCode == EG_ZERODIV .AND. oError:canSubstitute
      RETURN 0
   ENDIF
   IF oError:genCode == EG_LOCK .AND. oError:canRetry
      RETURN .T.
   ENDIF
   IF ( oError:genCode == EG_OPEN .AND. oError:osCode == 32 .AND. oError:canDefault ) .OR. ;
      ( oError:genCode == EG_APPENDLOCK .AND. oError:canDefault )
      NetErr( .T. )
      RETURN .F.
   ENDIF

   cMessage := iif( oError:severity > ES_WARNING, "Error ", "Warning " ) + ;
      iif( HB_ISSTRING( oError:subsystem ), oError:subsystem, "???" ) + ;
      "/" + iif( HB_ISNUMERIC( oError:subCode ), hb_ntos( oError:subCode ), "???" )
   IF HB_ISSTRING( oError:description )
      cMessage += "  " + oError:description
   ENDIF
   IF ! Empty( oError:filename )
      cMessage += ": " + oError:filename
   ELSEIF ! Empty( oError:operation )
      cMessage += ": " + oError:operation
   ENDIF
   IF ! Empty( oError:osCode )
      cMessage += " " + hb_StrFormat( "(DOS Error %1$d)", oError:osCode )
   ENDIF

   n := 1
   DO WHILE ! Empty( ProcName( ++n ) )
      cMessage += Chr( 10 ) + hb_StrFormat( "Called from %1$s(%2$d)", ProcName( n ), ProcLine( n ) )
   ENDDO

   FWrite( NOCA_STDERR, cMessage + Chr( 10 ) )

   ErrorLevel( 1 )
   QUIT

   RETURN .F.

STATIC FUNCTION NocaStripCr( cLine )

   IF Right( cLine, 1 ) == Chr( 13 )
      RETURN Left( cLine, Len( cLine ) - 1 )
   ENDIF

   RETURN cLine
