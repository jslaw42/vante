"""The German register courts GLEIF knows, by their court codes.

GLEIF's Registration Authorities List has one entry per court that keeps, or once kept, a
commercial register. `de-register` identifiers name a court by its code in the German
justice system's court list (XJustiz `GDS.Gerichte`). The table joins GLEIF's list as of
December 2026 with version 3.7 of the court list, by the court's name. Where the lists write a
name differently, as in "Berlin-Charlottenburg" and "Charlottenburg", the court was matched by
hand and checked against its state.

Add a court only when its match is certain. One that isn't listed gets no `de-register`
identifier, because a wrong code would merge two companies. `vante.schema.entities` holds the rules
for the suffixes some courts add to their numbers.
"""

COURT_CODES: dict[str, str] = {
    "RA000197": "R3101",  # Aachen
    "RA000199": "Y1201",  # Altenburg
    "RA000200": "D3101",  # Amberg
    "RA000201": "D3201",  # Ansbach
    "RA000202": "Y1101",  # Apolda
    "RA000203": "R1901",  # Arnsberg
    "RA000204": "Y1102",  # Arnstadt
    "RA000205": "D4102",  # Aschaffenburg
    "RA000206": "D2102",  # Augsburg
    "RA000207": "P3101",  # Aurich
    "RA000208": "M1305",  # Bad Hersfeld
    "RA000209": "M1202",  # Bad Homburg v. d. Höhe
    "RA000210": "T2101",  # Bad Kreuznach
    "RA000213": "R2108",  # Bad Oeynhausen
    "RA000214": "Y1301",  # Bad Salzungen
    "RA000215": "D4201",  # Bamberg
    "RA000216": "D4301",  # Bayreuth
    "RA000217": "F1103",  # Berlin-Charlottenburg
    "RA000218": "R2101",  # Bielefeld
    "RA000219": "R2201",  # Bochum
    "RA000220": "R3201",  # Bonn
    "RA000221": "P1103",  # Braunschweig
    "RA000222": "H1101",  # Bremen
    "RA000224": "U1206",  # Chemnitz
    "RA000225": "D4401",  # Coburg
    "RA000226": "R2707",  # Coesfeld
    "RA000227": "G1103",  # Cottbus
    "RA000228": "M1103",  # Darmstadt
    "RA000229": "D2201",  # Deggendorf
    "RA000230": "R2402",  # Dortmund
    "RA000231": "U1104",  # Dresden
    "RA000232": "R1202",  # Duisburg
    "RA000233": "R3103",  # Düren
    "RA000234": "R1101",  # Düsseldorf
    "RA000235": "Y1105",  # Eisenach
    "RA000236": "Y1106",  # Erfurt
    "RA000238": "M1602",  # Eschwege
    "RA000239": "R2503",  # Essen
    "RA000240": "X1112",  # Flensburg
    "RA000241": "G1207",  # Frankfurt (Oder)
    "RA000242": "M1201",  # Frankfurt am Main
    "RA000243": "B1204",  # Freiburg
    "RA000244": "M1405",  # Friedberg (Hessen)
    "RA000245": "M1603",  # Fritzlar
    "RA000246": "M1301",  # Fulda
    "RA000247": "D3304",  # Fürth
    "RA000249": "R2507",  # Gelsenkirchen
    "RA000250": "Y1203",  # Gera
    "RA000251": "M1406",  # Gießen
    "RA000252": "Y1108",  # Gotha
    "RA000253": "P2204",  # Göttingen
    "RA000255": "Y1205",  # Greiz
    "RA000257": "R2103",  # Gütersloh
    "RA000258": "R2602",  # Hagen
    "RA000259": "K1101",  # Hamburg
    "RA000260": "R2404",  # Hamm
    "RA000261": "M1502",  # Hanau
    "RA000262": "P2305",  # Hannover
    "RA000263": "Y1109",  # Heilbad Heiligenstadt
    "RA000266": "Y1302",  # Hildburghausen
    "RA000267": "P2408",  # Hildesheim
    "RA000268": "D4501",  # Hof
    "RA000269": "V1102",  # Homburg
    "RA000271": "D5701",  # Ingolstadt
    "RA000272": "R2604",  # Iserlohn
    "RA000273": "Y1206",  # Jena
    "RA000274": "T3201",  # Kaiserslautern
    "RA000275": "M1607",  # Kassel
    "RA000276": "D2304",  # Kempten
    "RA000277": "X1517",  # Kiel
    "RA000278": "R1304",  # Kleve
    "RA000279": "T2210",  # Koblenz
    "RA000280": "R3306",  # Köln
    "RA000281": "M1203",  # Königstein im Taunus
    "RA000282": "M1608",  # Korbach
    "RA000283": "R1402",  # Krefeld
    "RA000284": "T3304",  # Landau in der Pfalz
    "RA000285": "D2404",  # Landshut
    "RA000286": "V1103",  # Lebach
    "RA000287": "U1308",  # Leipzig
    "RA000288": "R2307",  # Lemgo
    "RA000289": "M1706",  # Limburg a. d. Lahn
    "RA000290": "X1721",  # Lübeck
    "RA000291": "T3104",  # Ludwigshafen am Rhein
    "RA000293": "P2507",  # Lüneburg
    "RA000295": "T2304",  # Mainz
    "RA000296": "B1601",  # Mannheim
    "RA000297": "M1809",  # Marburg
    "RA000298": "Y1304",  # Meiningen
    "RA000299": "D2505",  # Memmingen
    "RA000300": "V1104",  # Merzig
    "RA000301": "R1504",  # Mönchengladbach
    "RA000302": "T2214",  # Montabaur
    "RA000303": "Y1110",  # Mühlhausen
    "RA000304": "D2601",  # München
    "RA000305": "R2713",  # Münster
    "RA000306": "N1105",  # Neubrandenburg
    "RA000307": "V1105",  # Neunkirchen
    "RA000308": "G1309",  # Neuruppin
    "RA000309": "R1102",  # Neuss
    "RA000310": "Y1111",  # Nordhausen
    "RA000311": "D3310",  # Nürnberg
    "RA000313": "M1114",  # Offenbach am Main
    "RA000314": "P3210",  # Oldenburg
    "RA000315": "P3313",  # Osnabrück
    "RA000316": "V1107",  # Ottweiler
    "RA000317": "R2809",  # Paderborn
    "RA000319": "D2803",  # Passau
    "RA000320": "X1321",  # Pinneberg
    "RA000321": "Y1209",  # Pößneck
    "RA000322": "G1312",  # Potsdam
    "RA000324": "R2204",  # Recklinghausen
    "RA000325": "D3410",  # Regensburg
    "RA000328": "N1206",  # Rostock
    "RA000329": "Y1210",  # Rudolstadt
    "RA000331": "V1109",  # Saarbrücken
    "RA000332": "V1110",  # Saarlouis
    "RA000333": "V1111",  # Sankt Ingbert
    "RA000334": "V1112",  # Sankt Wendel
    "RA000336": "D4608",  # Schweinfurt
    "RA000337": "N1308",  # Schwerin
    "RA000338": "R3208",  # Siegburg
    "RA000339": "R2909",  # Siegen
    "RA000342": "Y1112",  # Sömmerda
    "RA000343": "Y1113",  # Sondershausen
    "RA000344": "Y1307",  # Sonneberg
    "RA000345": "P2106",  # Stadthagen
    "RA000346": "Y1214",  # Stadtroda
    "RA000347": "R2706",  # Steinfurt
    "RA000348": "W1215",  # Stendal
    "RA000349": "N1209",  # Stralsund
    "RA000350": "D3413",  # Straubing
    "RA000351": "B2609",  # Stuttgart
    "RA000352": "Y1308",  # Suhl
    "RA000353": "P2613",  # Tostedt
    "RA000354": "D2910",  # Traunstein
    "RA000355": "B2805",  # Ulm
    "RA000356": "V1115",  # Völklingen
    "RA000358": "P2716",  # Walsrode
    "RA000362": "D3508",  # Weiden i.d. OPf.
    "RA000363": "Y1114",  # Weimar
    "RA000364": "M1710",  # Wetzlar
    "RA000365": "M1906",  # Wiesbaden
    "RA000368": "T2408",  # Wittlich
    "RA000369": "R1608",  # Wuppertal
    "RA000370": "D4708",  # Würzburg
    "RA000371": "T3403",  # Zweibrücken
}
