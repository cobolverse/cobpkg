      *> Reads order.json, prints an invoice with a due date 30 days
      *> out. Everything but the arithmetic comes from cobstd.
       IDENTIFICATION DIVISION.
       PROGRAM-ID. ORDER-REPORT.
       ENVIRONMENT DIVISION.
       INPUT-OUTPUT SECTION.
       FILE-CONTROL.
           SELECT ORDER-FILE ASSIGN TO "order.json"
               ORGANIZATION IS LINE SEQUENTIAL.
       DATA DIVISION.
       FILE SECTION.
       FD ORDER-FILE.
       01 ORDER-LINE        PIC X(200).
       WORKING-STORAGE SECTION.
       COPY JSON OF COBSTD.
       COPY DATE OF COBSTD.
       01 EOF-FLAG          PIC X VALUE "N".
       01 PTR               PIC 9(5) VALUE 1.
       01 LINES-N           PIC 9(4).
       01 I                 PIC 9(4).
       01 IDX-TXT           PIC Z(3)9.
       01 QTY               PIC 9(5).
       01 PRICE             PIC S9(7)V99.
       01 LINE-TOTAL        PIC S9(9)V99.
       01 GRAND-TOTAL       PIC S9(9)V99 VALUE 0.
       01 SHOW-QTY          PIC ZZZZ9.
      *> Not PIC $$$,$$$,$$9.99: in gcobol 16.2 a floating currency
      *> sign stops floating after the program CALLs anything.
       01 MONEY-ED          PIC ZZZ,ZZZ,ZZ9.99.
       01 SHOW-MONEY        PIC X(14).
       01 MONEY-AMT         PIC S9(9)V99.
       01 M                 PIC 99.
       01 SKU               PIC X(10).
       01 PREFIX            PIC X(40).
       PROCEDURE DIVISION.
           MOVE SPACES TO STD-JSON-TEXT
           OPEN INPUT ORDER-FILE
           PERFORM UNTIL EOF-FLAG = "Y"
               READ ORDER-FILE
                   AT END MOVE "Y" TO EOF-FLAG
                   NOT AT END
                       STRING FUNCTION TRIM(ORDER-LINE) " "
                           DELIMITED BY SIZE INTO STD-JSON-TEXT
                           WITH POINTER PTR
                       END-STRING
               END-READ
           END-PERFORM
           CLOSE ORDER-FILE

           MOVE "PARSE" TO STD-JSON-OP
           MOVE 0 TO STD-JSON-TEXT-LEN
           CALL "STD-JSON" USING STD-JSON
           IF STD-JSON-STATUS NOT = "00"
               DISPLAY "order.json: bad JSON (" STD-JSON-STATUS ")"
               STOP RUN
           END-IF

           MOVE "GET" TO STD-JSON-OP
           MOVE "$.customer" TO STD-JSON-PATH
           CALL "STD-JSON" USING STD-JSON
           DISPLAY "INVOICE FOR " STD-JSON-VALUE(1:STD-JSON-VALUE-LEN)

           MOVE "$.date" TO STD-JSON-PATH
           CALL "STD-JSON" USING STD-JSON
           MOVE STD-JSON-VALUE(1:10) TO STD-DATE-ISO
           MOVE "FROM-ISO" TO STD-DATE-OP
           CALL "STD-DATE" USING STD-DATE
           MOVE STD-DATE-RESULT TO STD-DATE-A
           MOVE 30 TO STD-DATE-N
           MOVE "ADD-DAYS" TO STD-DATE-OP
           CALL "STD-DATE" USING STD-DATE
           MOVE STD-DATE-RESULT TO STD-DATE-A
           MOVE "TO-ISO" TO STD-DATE-OP
           CALL "STD-DATE" USING STD-DATE
           MOVE "DOW" TO STD-DATE-OP
           CALL "STD-DATE" USING STD-DATE
           DISPLAY "DUE " STD-DATE-ISO " ("
               FUNCTION TRIM(STD-DATE-NAME) ")"

           MOVE "SIZE" TO STD-JSON-OP
           MOVE "$.lines" TO STD-JSON-PATH
           CALL "STD-JSON" USING STD-JSON
           MOVE STD-JSON-SIZE TO LINES-N
           MOVE "GET" TO STD-JSON-OP
           PERFORM VARYING I FROM 0 BY 1 UNTIL I >= LINES-N
               MOVE I TO IDX-TXT
               MOVE SPACES TO PREFIX
               STRING "$.lines[" FUNCTION TRIM(IDX-TXT) "]."
                   DELIMITED BY SIZE INTO PREFIX
               MOVE SPACES TO STD-JSON-PATH
               STRING FUNCTION TRIM(PREFIX) "sku"
                   DELIMITED BY SIZE INTO STD-JSON-PATH
               CALL "STD-JSON" USING STD-JSON
               MOVE STD-JSON-VALUE TO SKU
               MOVE SPACES TO STD-JSON-PATH
               STRING FUNCTION TRIM(PREFIX) "qty"
                   DELIMITED BY SIZE INTO STD-JSON-PATH
               CALL "STD-JSON" USING STD-JSON
               MOVE STD-JSON-NUMBER TO QTY
               MOVE SPACES TO STD-JSON-PATH
               STRING FUNCTION TRIM(PREFIX) "price"
                   DELIMITED BY SIZE INTO STD-JSON-PATH
               CALL "STD-JSON" USING STD-JSON
               MOVE STD-JSON-NUMBER TO PRICE
               COMPUTE LINE-TOTAL = QTY * PRICE
               ADD LINE-TOTAL TO GRAND-TOTAL
               MOVE QTY TO SHOW-QTY
               MOVE LINE-TOTAL TO MONEY-AMT
               PERFORM FORMAT-MONEY
               DISPLAY "  " SKU SHOW-QTY " x " SHOW-MONEY
           END-PERFORM
           MOVE GRAND-TOTAL TO MONEY-AMT
           PERFORM FORMAT-MONEY
           DISPLAY "TOTAL" SHOW-MONEY
           STOP RUN.

      *> MONEY-AMT as "       $349.99", the dollar sign before the
      *> first digit.
       FORMAT-MONEY.
           MOVE MONEY-AMT TO MONEY-ED
           MOVE MONEY-ED TO SHOW-MONEY
           MOVE 1 TO M
           PERFORM UNTIL M > 13 OR SHOW-MONEY(M + 1:1) NOT = SPACE
               ADD 1 TO M
           END-PERFORM
           MOVE "$" TO SHOW-MONEY(M:1).
