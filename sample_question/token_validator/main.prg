/*
 * Route optimizer: shortest Manhattan route from the start, through every house
 * in any order, to the end. Bitmask DP over the visited houses.
 *
 * Clipper arrays are 1-based: aPts[ 1 ] is the start, aPts[ 2 .. K + 1 ] the
 * houses and aPts[ K + 2 ] the end; house u owns bit u - 1 of a mask.
 */

#define INF 1000000000

PROCEDURE Main()

   LOCAL nK, aStart, aEnd, aPts, aDist, aDp
   LOCAL nI, nJ, nU, nV, nMask, nBit, nNext, nCost, nLimit, nBest

   NocaReadNum()               // L: grid height, not needed
   NocaReadNum()               // C: grid width, not needed
   nK := NocaReadNum()

   aStart := ReadPoint()
   aEnd := ReadPoint()

   IF nK == 0
      NocaWriteLn( Manhattan( aStart, aEnd ) )
      RETURN
   ENDIF

   aPts := { aStart }
   FOR nI := 1 TO nK
      AAdd( aPts, ReadPoint() )
   NEXT
   AAdd( aPts, aEnd )

   aDist := Array( nK + 2, nK + 2 )
   FOR nI := 1 TO nK + 2
      FOR nJ := 1 TO nK + 2
         aDist[ nI, nJ ] := Manhattan( aPts[ nI ], aPts[ nJ ] )
      NEXT
   NEXT

   // aDp[ nMask + 1, nU ]: shortest path from the start that visits exactly
   // the houses in nMask and stops at house nU.
   nLimit := hb_bitShift( 1, nK )
   aDp := Array( nLimit, nK )
   AEval( aDp, {| aRow | AFill( aRow, INF ) } )

   FOR nU := 1 TO nK
      aDp[ hb_bitShift( 1, nU - 1 ) + 1, nU ] := aDist[ 1, nU + 1 ]
   NEXT

   FOR nMask := 1 TO nLimit - 1
      FOR nU := 1 TO nK
         IF hb_bitAnd( nMask, hb_bitShift( 1, nU - 1 ) ) == 0 .OR. aDp[ nMask + 1, nU ] == INF
            LOOP
         ENDIF
         FOR nV := 1 TO nK
            nBit := hb_bitShift( 1, nV - 1 )
            IF hb_bitAnd( nMask, nBit ) != 0
               LOOP
            ENDIF
            nNext := hb_bitOr( nMask, nBit ) + 1
            nCost := aDp[ nMask + 1, nU ] + aDist[ nU + 1, nV + 1 ]
            IF nCost < aDp[ nNext, nV ]
               aDp[ nNext, nV ] := nCost
            ENDIF
         NEXT
      NEXT
   NEXT

   // Every house visited (mask nLimit - 1, row nLimit), then on to the end.
   nBest := INF
   FOR nU := 1 TO nK
      nBest := Min( nBest, aDp[ nLimit, nU ] + aDist[ nU + 1, nK + 2 ] )
   NEXT

   NocaWriteLn( nBest )

   RETURN

STATIC FUNCTION ReadPoint()

   LOCAL nX := NocaReadNum()
   LOCAL nY := NocaReadNum()

   RETURN { nX, nY }

STATIC FUNCTION Manhattan( aP, aQ )

   RETURN Abs( aP[ 1 ] - aQ[ 1 ] ) + Abs( aP[ 2 ] - aQ[ 2 ] )
