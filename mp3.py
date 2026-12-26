"""YouTube vers MP3, directement sur l'iPhone, dans l'app a-Shell.

    python3 ~/Documents/mp3.py "https://youtu.be/..."

Le MP3 arrive dans Fichiers > Sur mon iPhone > a-Shell > MP3.
À utiliser pour vos propres vidéos, ou celles que vous avez le droit de télécharger.

Encodeur MP3 inclus en fin de fichier : @breezystack/lamejs 1.2.7, licence LGPL-3.0,
https://github.com/shijinyu/lamejs (d'après LAME, https://lame.sourceforge.net).
"""
import base64
import json
import re
import shutil
import subprocess
import sys
import time
import zlib
from pathlib import Path
from urllib.parse import quote

DOCUMENTS = Path.home() / "Documents"
SORTIE = DOCUMENTS / "MP3"
OUTIL = DOCUMENTS / ".mp3-outil"
MODULES = OUTIL / "modules"
DERNIERE_MAJ = OUTIL / "derniere-maj"
DEBIT = 192
FREQUENCE = 44100
MORCEAU = FREQUENCE * 4 * 30  # 30 s de son stéréo 16 bits
SEMAINE = 7 * 24 * 3600


class Echec(Exception):
    pass


def commande(*args, timeout=600):
    return subprocess.run(list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, errors="replace", timeout=timeout)


def preparer():
    """Installe yt-dlp au premier lancement, puis le met à jour chaque semaine."""
    OUTIL.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(MODULES))
    present = (MODULES / "yt_dlp").is_dir()
    if present and DERNIERE_MAJ.exists() and time.time() - DERNIERE_MAJ.stat().st_mtime < SEMAINE:
        return
    print("Mise à jour de yt-dlp..." if present else "Première utilisation : installation de yt-dlp...", flush=True)
    r = commande("pip", "install", "--upgrade", "--disable-pip-version-check", "--quiet",
                 "--target", str(MODULES), "yt-dlp", "certifi")
    if (MODULES / "yt_dlp").is_dir():
        if r.returncode == 0:
            DERNIERE_MAJ.write_text("")
    else:
        raise Echec("Installation de yt-dlp impossible.\n" + (r.stderr or r.stdout)[-600:])


def telecharger(lien, dossier):
    import yt_dlp

    def suivi(d):
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        if d["status"] == "downloading" and total:
            print(f"\rTéléchargement : {100 * d['downloaded_bytes'] // total} %", end="", flush=True)

    options = {
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        # Ce client n'a pas besoin de moteur JavaScript, absent sur iPhone.
        "extractor_args": {"youtube": {"player_client": ["visionos"]}},
        "noplaylist": True,
        "playlist_items": "1",
        "fixup": "never",
        "outtmpl": str(dossier / "source.%(ext)s"),
        "progress_hooks": [suivi],
        "match_filter": yt_dlp.utils.match_filter_func("!is_live"),
        "quiet": True, "no_warnings": True, "noprogress": True,
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(lien, download=True)
    except yt_dlp.utils.DownloadError as e:
        DERNIERE_MAJ.unlink(missing_ok=True)  # la prochaine tentative mettra yt-dlp à jour
        if "not a bot" in str(e):
            raise Echec("YouTube bloque momentanément cette connexion. Réessayez plus tard, "
                        "ou passez du Wi-Fi à la 4G/5G.") from None
        raise Echec(f"{e}\nRelancez une fois : l'outil se mettra d'abord à jour.\n"
                    "Les vidéos « pour enfants », privées ou avec limite d'âge ne passent pas.") from None
    print()
    if info and info.get("entries") is not None:
        raise Echec("Partagez une vidéo, pas une playlist ou une chaîne.")
    sources = list(dossier.glob("source.*"))
    if not sources:
        raise Echec("Aucun son récupéré (les directs en cours ne sont pas pris en charge).")
    return sources[0], info


def jsc(programme, dossier):
    """Exécute du JavaScript dans a-Shell. La page reste chargée d'un appel à l'autre."""
    script = dossier / "etape.js"
    script.write_text(programme, encoding="utf-8")
    return commande("jsc", str(script))


# Une instance de l'encodeur reste dans la page : les morceaux s'enchaînent sans coupure.
ETAPE_JS = """
(function (r) {
  try {
    if (r.debut) globalThis.__mp3 = new lamejs.Mp3Encoder(2, r.frequence, r.debit);
    var enc = globalThis.__mp3, morceaux = [], taille = 0;
    function garder(b) { if (b.length) { morceaux.push(new Uint8Array(b)); taille += b.length; } }
    var brut = atob(jsc.readFileBase64(r.entree)), n = brut.length >> 2;
    var g = new Int16Array(n), d = new Int16Array(n);
    for (var i = 0, p = 0; i < n; i++, p += 4) {
      g[i] = brut.charCodeAt(p) | (brut.charCodeAt(p + 1) << 8);
      d[i] = brut.charCodeAt(p + 2) | (brut.charCodeAt(p + 3) << 8);
    }
    for (var j = 0; j < n; j += 1152) garder(enc.encodeBuffer(g.subarray(j, j + 1152), d.subarray(j, j + 1152)));
    if (r.fin) { garder(enc.flush()); delete globalThis.__mp3; }
    var texte = '';
    morceaux.forEach(function (m) {
      for (var k = 0; k < m.length; k += 8192) texte += String.fromCharCode.apply(null, m.subarray(k, k + 8192));
    });
    jsc.writeFileBase64(r.sortie, btoa(texte));
    return 'ok';
  } catch (e) { return 'erreur : ' + e; }
})(%s);
"""


def encoder_js(pcm, brut, dossier):
    """Encode en MP3 avec lamejs, car le ffmpeg d'a-Shell n'a pas d'encodeur MP3."""
    encodeur = zlib.decompress(base64.b85decode(LAMEJS)).decode() + "\nglobalThis.lamejs = lamejs;\n'ok';\n"
    pret = "typeof jsc + typeof lamejs;"
    for essai in range(4):
        if essai:  # la page d'a-Shell peut être encore en chargement
            commande("jsc", "--reset")
            time.sleep(3 * essai)
        jsc(encodeur, dossier)
        etat = jsc(pret, dossier)
        if "objectobject" in etat.stdout:
            break
    else:
        raise Echec("Le moteur JavaScript d'a-Shell ne répond pas : " + (etat.stderr or etat.stdout)[-200:])

    total, lu = pcm.stat().st_size, 0
    entree, sortie = dossier / "morceau.pcm", dossier / "morceau.mp3"
    with pcm.open("rb") as source, brut.open("wb") as cible:
        while lu < total:
            donnees = source.read(MORCEAU)
            entree.write_bytes(donnees)
            sortie.unlink(missing_ok=True)
            demande = {"debut": lu == 0, "fin": lu + len(donnees) >= total, "frequence": FREQUENCE,
                       "debit": DEBIT, "entree": str(entree), "sortie": str(sortie)}
            r = jsc(ETAPE_JS % json.dumps(demande), dossier)
            if not sortie.exists():
                raise Echec("Encodage interrompu : " + (r.stdout + r.stderr)[-300:])
            cible.write(sortie.read_bytes())
            lu += len(donnees)
            print(f"\rConversion en MP3 : {100 * lu // total} %", end="", flush=True)
    print()


def convertir(source, dossier, info):
    final = dossier / "final.mp3"
    tags = ["-metadata", f"title={info.get('title') or ''}",
            "-metadata", f"artist={info.get('artist') or info.get('uploader') or ''}", "-id3v2_version", "3"]
    base = ["ffmpeg", "-y", "-nostdin", "-loglevel", "error"]
    # Au cas où une version d'a-Shell fournirait l'encodeur, c'est le chemin le plus rapide.
    r = commande(*base, "-i", str(source), "-vn", "-c:a", "libmp3lame", "-b:a", f"{DEBIT}k", *tags, str(final))
    if r.returncode == 0 and final.exists() and final.stat().st_size:
        return final
    final.unlink(missing_ok=True)
    pcm, brut = dossier / "son.pcm", dossier / "brut.mp3"
    r = commande(*base, "-i", str(source), "-vn", "-f", "s16le", "-ac", "2", "-ar", str(FREQUENCE), str(pcm))
    if not pcm.exists() or not pcm.stat().st_size:
        raise Echec("Lecture du son impossible : " + r.stderr[-300:])
    encoder_js(pcm, brut, dossier)
    commande(*base, "-i", str(brut), "-c", "copy", *tags, str(final))
    return final if final.exists() and final.stat().st_size else brut


def nom_de_fichier(titre):
    nom = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", titre)
    return re.sub(r"\s+", " ", nom).strip(" .")[:80].strip(" .") or "audio"


def main():
    lien = re.search(r"https?://(?:(?:www|m|music)\.)?(?:youtube\.com|youtu\.be)/[^\s\"'<>]+", " ".join(sys.argv[1:]))
    if not lien:
        sys.exit("Donnez un lien YouTube, par exemple :\npython3 ~/Documents/mp3.py \"https://youtu.be/...\"")
    dossier = OUTIL / "travail"
    try:
        preparer()
        shutil.rmtree(dossier, ignore_errors=True)
        dossier.mkdir(parents=True)
        source, info = telecharger(lien.group(), dossier)
        nom = f"{nom_de_fichier(info.get('title') or '')} [{info.get('id')}]"
        SORTIE.mkdir(exist_ok=True)
        try:
            resultat = convertir(source, dossier, info)
        except (Echec, OSError, subprocess.SubprocessError) as e:
            secours = SORTIE / (nom + source.suffix)
            shutil.move(str(source), str(secours))
            sys.exit(f"\nLa conversion en MP3 a échoué, mais le son est gardé : MP3/{secours.name}\n{e}")
        cible = SORTIE / (nom + ".mp3")
        shutil.move(str(resultat), str(cible))
        print(f"\nTerminé : {cible.name}\nFichiers > Sur mon iPhone > a-Shell > MP3")
        try:  # affiche le MP3 dans l'app Fichiers
            commande("open", "shareddocuments://" + quote(str(cible)), timeout=20)
        except (OSError, subprocess.SubprocessError):
            pass
    except Echec as e:
        sys.exit(f"\n{e}")
    finally:
        shutil.rmtree(dossier, ignore_errors=True)


LAMEJS = (
    "c-qXp3s)OE(k}d0X3pZv@<ldM-`tJqWC016gj+%qvg5__YD^OojA3I#Aba@l=XoUc%{JMYnfH9_&CJFvsZ^3mRi&zGNqwK({$rF}rQav<`Q3Oh"
    "y|^CNwp9JE|8qA<|1p`~UJR!Hr+W{e`!xRRshh$4<4aQeQUB{Uo!;G!|1nN~{9|W44cBgOlSkw~<zScTJeUgR;l3<@bDep(KW5=JN7u<>$Yc>@"
    ";LSt+sc~MM*M77|>G<1p7{{t^E3&<wJgI9Ee2w|s{Sp6YPevDmw5ICa^XuCh%f7_D6Y(>a-Jh#pyFZ)F`j__2-DFtP$m?B;?n}|?>tD3`<-cw9"
    "^>eLm{i4;&|F+ew=UQF*MXQ_|J175D<4ZG*6ZTN^>|xqIzZi`Q{{A7piZ9})?oo34?d~caPbYcLoO;&OokTNtay9EUp3&Zq-km&&^LjmX(oIJY"
    "mQt;+to5Y~{_{x>Y)P?0ORAl4#DnXb$GKjKJ6ZoL!}UG>+Pst9udCm?^)Ee)_5_sqik~L|B-eLSptDcyo7;==bTlp@tp7E*9#5`EX?t}2jVxaQ"
    "Jue_DfbHbwX7pIIIU*lu-3;Na9>QDIK6?M*qZ6yPr#wfwe&DzrS4O@PDBD~+`q<w+*iy369XmOD$#lq;l+>N7!1upYD6+Ut<7-J1y-`Fx9bQb@"
    "*SBXE<75>7czUDSli~I4w0}Cf9$fa5(dha|dKQz}059ue24HY~cQYyg)EvOs#pEU(PYMuc4g`}nD9T;S%9;hgrtQ78Fa6JJyPw{~t|y()asAX)"
    "#VGC<jpAOl?@w?0*XQRN>%H!|&Aggsc`DDl9cFn>o|l~7W|?lOasle)xo7ElayOdBB_KV9Ka<KVK8dd~{_E&*GEJ{mmX!E>db@Xhmag0@p>^!a"
    "*Hj#lF6$)A${Qs<O)o|(Z<Ww;K3O?T1={Xw8R(B!mQ3>Wahk4tN%ZsC_1)<xUHQYL&NbFQ(jtLcf0`s1dF4y~i2T<kp(keLvXnsC7T9?*Nm1};"
    "@+7WP@h&Z9;B`{d8sS}<siy0+`!0=@rooT+s}#^nZ8L811&<sSRMC&N85blM&v_rk_xM)T>O}+ZfuE>e$Guitd7<MwZs>bbx>73PI&D{m%2Saa"
    "1#aL4zHp+T?Mc`3A}?@5rxOGs4BfUuPS`;;$8#N_@Xu{WUdQb~1XagVLP@{Vb~?%p{0KmP)Df=q+a2(or#eo@50!(QHhK^_VI(_Fh#nxT9r~`T"
    "!cd_#g--awkJ_FSN$GiR=s~zW(UDQx52GjwP{nmUz&N35N9cy*L`tfTX!)TNwS&M5-2jbwfoO%Q(+-@-RnqNvVW3>m>IA41_(2q6Xi?O0M9XXY"
    "k>><a<VLE4&Ih6$$-wnGDu|?t6dpudp=H-YmjR$0Vrnbj3xXi>r0)ThABDp8+9Xfd2}xsM@-bl5Mx~CAj-gYIFW4!c0|61jF!Vu7zvH%vL8_n="
    "nJf$rGbR1V$6P5NWO5X$bzA^PVdQy^CtSd|j&#s#5Z~=|NX(9sAeN5?9duKL!gt$&FEN?Q_gxSJoeDy)jixXhg>g9ni0Oa|L4eM8Kue4c^ANN_"
    "kkD6{D;avC70Iw2fgRic^Av&FAaK+UT^WQSvN0q#!Yn{FD>njiPBQu~FykOV*g<_K3@~m1#8QDO9{9|0{GdZ>2Ix2F0iFU%>A1oTz^@%r-9txw"
    "v;k_O<DiY-2|@)j2jC2_FdD<8y6gsK24h0M0;#81$_T6pgl#a6(+R=DAvx3a+YWdO#h|F8z%8Jr2POn5oe=W_7IWKJT*4068H5B?0^xN?aqu&y"
    "9Nefnprw!Y-Hz%+0YJzrzCxF{KKWn)FCyu{NKsotd_V?pz3+>b0`s@Q&|poaC=3zvFjo#}-XZ?L1^O0<AU%#w0=IN9#~3a+7+e=1C0*YY5Df{I"
    "c74y6VdQv`rY9x}l7LBd0tG1&Zl~SxSyOf(L2kq>G$_%$%V7o`2(JKA%(4f0L02*PpeI(1u-$<~fFnDg5ctzm4rCnyq(D(8bis^XfR05$NcQkM"
    "jv_%J6rAz^8bYGepr}GtfR4Iu6p|^0C)+-$0ycD6JrIEk$erLK@PowE3w9ZdhFR>8*L_g5<N012>;*XVTm>Pi7eU=<IaML+lgcV=J03U^oq%%d"
    "bULIcc*g^|AdtT6OHV*+Kq^V_NJS2~2Q&_RNB|fN<^|?fb0`!7ng<_aROp&;BQT>68i8<7N<f6VZL|(0fVRR2s?!IBeP}#IDFMz1<OB*TGY?XQ"
    "=>l6TObc=#RSt9uMg~Fl{dN@klJW*sNO4dQ8=txqYyi&1ygSrou!E>Pp~}G2U~G_pnhV1XC^^FKcx^O>`3CDjJ3GR|u))V(6hZjVR|qmyA?5+P"
    "1bR|-4CNwF!6AvM90TS7JA~HjL=N;YSB4gN3L2=>k(4*I0isj8VOfY=Z~{i;cA!tGAt4-4J_>y2X=+j-IvA4gVA#+(-~{kKrT_~P`i`lBP(VaL"
    "Y?pc#JPEQyP_bZWc9KdD<cxe&B!wL+1UD3zCI?ajEd=Qx1wqch!7@W`(F&ZC4th$gQjR0>AH)rk1sI3_pp~F%qYyp7asj2pH7-zC6(G#$F6aq*"
    "cpQQQKJb7RszQOCA@4qNT4XFjf!-XZB=KN=aoR&4=s-lQGcCv^vY?ka$sR-qnl}WAF*l$Xx(>}lf`V1K;9@n9pbr?P%>~$#m}3ZtL-cJI%n1sE"
    ">=I&%p$U&8gldeaK`{9kP6xA$RvgGEm>a7D6nPt(6Iz)~`4o2y73;4Xk`;jv>N5aypi?lnp^&jmg7t$Aj0DbjK)RqwF6}-z2rDi03B(@D3dZZA"
    "hU-GTfejsW0D2fJj8FcJ93c0=jnESk0)_Pl+~`uxdVvQeL_r2Mp$5441U`lcl`gT)aiLLA&d`=2U?5Qrm>66`wI^w(aA{*Tid6`E1k}S)30Cwv"
    "FmS+Jm<fzDf;_fC3UH1O)dhtLbwgUBb<)U%8pMohTDn97B49NnM}jv{6-pQX_kE~USVa&>=(bJ(4G+NyJEW$|bqq9x{sOZ=J`@Ik5rh0(-^mAP"
    "PAeP`9ZE>c8knrZg#;4AB^e4D)buz@5flv+Jr*A{h$RZ^LWHW|Tww1AkMjT>i4lS>0SpcgBG|_IfCjP9fGpq^j0vj`)v}_c6DaZ`#uG&30`xrs"
    "fsjYT57PuG4FToRs8SL(1~dt4hBSY${>*q|$eQ!eNL46LC~HU;28F5CR0aD$<q(qVF{nze_1R~T2Am6_M>nu0f!Bc;1i?BE34lm|m$1UY?1X}+"
    "CJ0Gs-wh+J>O)7<6`Tg00#)a8lprhCU5o{$0#p;26J!NZJiW?8*I;N^f!ZCKW0)W4XD%jKJE7>%{Sd5-24w{0AIUZdfVJ9JP@|eM&|Ga4()gv}"
    "L8-@7(N2acMqNn1XaOrp0lft(f^l3b+cs2}N9Kkofx}>fx)_4wLW*8e?SrHcT?k4<jqFn!f}|lWI?O_cb{cpW)Z=R6`TRd|!=wh!Lvgtnrqm01"
    "3pyQ8s0E&+nM-m)!L(_+Q)9xWLUS+xV7k&Grn;xqPpNmMLwgDM(GD~;E1{1b%E+vqpj8e&rmlq;gL-1VmzYLc{U9Fj!c?Y3)*&uPCngF44BjO{"
    "eaaXhxHf{XDE46KHkKTp>lr#iDR;D;k7X9N0L={OhBlQ9Rti0VpanVsD+fFTCIOLYK7;q@98mj%iHMuZ!huS`T7WTolqO7-50M0F7^@yE1CRyH"
    "Q;r-u4RCZ|QE=&k!q83zys1#rGs1EP?&FGs6$mRKIw{eZt7kS_l(2AP6$$8|nB^u2jUf<X&cL2vDEeVoYa(hItP`}cVJ&er!}<yP2h#vXcj-Mq"
    "7e=(;VUA&qCwsc&tI(%<q{z0(Oxg+!xlTc~W4-ZdF3`NAvD|`XKy4I~O0XZvFpB;Hh6IVGF$dyd#RWM6`eT@GTC|ELB0U_3*&U_H8Cq2V%Mda`"
    "iwW52u%T<<EszCv4)i6w5SQLShXMkX3!@E&7^E<OZB255b->2thY<9DBxB+7p(vm>Km(G2HWOGKY9S({fgM3lF2Y!nVVA+1binhJqJSC-Mir(3"
    "&3jt>Fl}H3a5a=P9Vtv*n>2#mgl<7nXfS}v;3cSkx+64fP!m3Co9hBvg(lzvPA9U>g$oLmW&;Hr{L>EL4{;g9f(O+?)d1y$I(iAAAxAG0s}jTr"
    "gT^9&akoP*Rb2ce1%qxU3;>6Gigkr5)1h6DrHST0xdV0qJs@au>Qy*Bo>t@#);6@T_RV1zfi_%IB<Kafp<jXlgQgv+jZCl##FOlYg$1HS?^e-@"
    "=HdZYkqbBYgXRy`ABqx$Skhp}fT1fr&028cVWViXSAvEv4Kqv`BM)Q}EHa=oSh0<j5uP>N4JbaX4MP{MCOmI=9#E<-S0~V$1~I7$j8uMDw&BCU"
    "lnC`gBwgJmBn3m(fdf!gFysM&gJQ?R;8JPM>!+6X8Zekh8%2?3CGF_JrGP&ObuL0WkdgNPWuT09f)Z)NVutX#9yBXmPY{<r2o$WM6a+M|V5Wrd"
    "RG^;FD{Z1<H3KUITsP>72n-EIiXta?6n5GToKw1x5jzPr)}fli6h_pe=(}qM1D_lN1baf5Ag-8v;DiqV4Ta?eLy4#}sXbw+>$Mikm7X5R5tJ4O"
    "1Rn$*A4UXrg5Xh$KuJJva{Yo*Ry2no3DDE9^Uw#-786T7M)!lFAJO7~bV_>lv?ge`V-3YRf%TH63VdQn2PPS&6L^%10F)j2s^cQCaloyV9V|`g"
    "I&~I!+2hKDB?9Du!w37uk+gmz+Jay;s8;%}bS$AcJr_(u<1nB;7Y=-Y4ww=%4`u5(<Ua}+=<726KrfAgNy{CJv&6~@VGrmqwYdtyKE;v|a22O%"
    "1$zd32MR{oJA#^X+5x>#kLImQ=8LE^7+HhtC@OlO2i>uvcr>CI1!I#CPM1qNr~&PZe2^3b1@A!}=*cxCjo3QWIOGrt2taz>h-9bn#e~5dZGYJT"
    "qo*zKIdm+;A6~e)6hZ`sah|CQhZ1w?Ig3i+O~OvZ)1pF$L<yfMR5Wjb=L+c~JXZ!e^XSKh+8<;rhJWB+P(~sh27_wCDi0Ba(MSo2XzR!}O{xsU"
    "r)GlL0A)-z1j#{AN6-X>q6#7HSeHEd_Am<>M<ah3s1xxmh8j4RF$}x4xYu(SoP^CysYI9D6v86F{Peb9E+|H=Je>*Qmy9gom+_2HXDZDPP~u$b"
    "&>LiSgw}HmfiWb2Rl#O1fUM$-blyzkk#1+Eo2GF}A$2!xA#kCitLs2msNHdB0N-Z9@`vcr)MC7=qcgFtfEU>~RElFEp?E{uZj9wZb^9h0^9}C?"
    "YdOOyQD_Fl#hAfKx|isv&V(&Y?oc$3u+AIGX`7CL1URS+EbGkH!rr$QcE7c-|E+}sXw8fuu(^wd&{{Z#*32M$)8ECTs7{Py_@`B!L(k^U%(lg_"
    "kTF^ddFUC~8NA-YK3Fm=;G+}qze)-$&YAA3-xdS+zY_!ZzY_yzkr?>D6a!k59+wO{=e}ilI0`f>vG$_Rc`n>BkA@a}QBv260o*$6|1b`XKQ>pw"
    ">Y(C<c>`O`VgT`>BH?{@7?=udE(6?*f5Ik%ljvJ!gZPpj@FLJ>$2R8Bq=5Ct1v^B$dJwYozZMo%Iz4o=Kxo%YT#G&ctvtRqlCZ|C^uQ9J#~bLD"
    "jP!sVbzB7lXRxBf7{y#9f`MEPo5lzOvJBF|fT5-8(=&rpM#tLK?;+@dLcvJuBm^*(I`H%0yKp&n81@B^Vm+kC?94RfF}MxO2^N-g7|+A<;kA9f"
    "jX_iJejPeVeD%ZVKKQ#spE97C!gl~*au{(ggVr!}fdlk)`N~3KP~dSc?vmkgU)usO4M86T&T~L^cyetldKe8_>Cj9IO^6kyP)JUM&FD()JTN?l"
    "e=ftjaIZvLzmf4Z+4;JyBianr(A{N6`DzQsF0(v%nyw;M0*}FFMjv2>c4z}Rk`|SI?Lg;-krc>T#5aDeHsc{355_YP0Wx6MU=LHSVFJKbqH)YT"
    "zJ>&Lu(RWt@ICDoI5M<ODG5lSfApc?9KvmZ6^4}`IU(ObM%pZ(BrxC%j}k71jtbLf22ouGQuua6k%f^14^r`c24BwsDRbb4VVWqmlvka@fCc03"
    "jC<>hh_8%%$rz(_z=dV5UdYr7d3q5`i-khIP{tRE_(BO^DBv^lZ8h;C@m?g|3x&J2P`~~+3$?p&q4xich1&UV7izU|p|)#WYvF?QKfX|Bco(j8"
    "i&yFsaTTxizPFFI4?cYCfBfU{&51ae%bCcztao!cQyGK9`4Ry9A+WH6cLYPX0)7z~9wm%J3$irI1mm!<x?%haI-^i<FjWP32EIPZV3G4x0gU&P"
    "VvoY7+MPHPX|V%o6r=h>eAdM1FsB$&AhzR{^1Iusvb)`Enmr9SVqNTXZ{pXzQM0AwiCB;CdJj!3E#67vM(iL36eeMzVA-!X4HQIOLp3#+O<Az8"
    "0E>bWlu1~iP66aPB_NZqKtT>vfoWBM{2Zv#TC38WmjhLM-l}%p&A~D<Sg<M~91F$*-!$4Xwfu6UssMuqFM-*V0h1*tuwMzvqzqIESKyU^f>OVV"
    "ZpjivX?$)DP{GkEBk^*WYHwPV?)U{%Wn|ev*BcrP6L=HvwAMx1b7gb8;he-fO`TFEMW7BVjG8fc|E$##56$M2=1}mbxR>IzyOT}TNu$E8mJ_lm"
    "!CcjJrWc;H3|pSm8x_vAY>~}QUL%wzO+KKetr3=Hg)CxcDz5?MV;VtKTcuOt3bKoxwxWvXnO0cW)**+ta>lolSk&kQb|k23YxsGMY$R@}2238?"
    "MkgP<m)FQg;+3m-(lo-lwu+lq;YctG@p@}VoW|?T9cYHMr-+lk{t5CqohR{WQ$NX*_+IKcMj;;c<O4oFZS9zOO}YuHf}2`t4<zNErpXZcZ=Bdp"
    "1YixJVI#sSmMa4rY1n8HY(Q8?mmAnXKL<H%$H`$kgmqc&8rY78?JR=z2<x%jGqCy@e=}Gt-Z`*OV4ncK0oKp>y9n4Ju<m7GfKBfm0^10W0dxtd"
    "yVx;+y6gB`02TnP*ditV*k%)jZ6S&CMq@pLt;Eix{@YA6ghdwXnKcm7rYuC!Tf+~DoqGK@gULIpdBMPVHkH9hj!rW{Xhx@*!;uBeLYdP{5m<9U"
    "WPmky;O_!prCCjBbjmQB((R~%*&LN~kTTq6*v;^p(k-cIA-HBZrKz9{%PCD)Rj?e)_Z(dFoYDkQhU=6jvg*u(xAgd%IkU;doR{~erAg4t`Ascm"
    "zEbbKoalzDE&Ufj`Z>i7OIzYEfRqJ6EVVP@%!`#OQNzGylvx04L_4&^U8poV1?51{W~M4sXR+SMz_UPVjatJnOFh>hIp@Sl71XtiQqL7g&NWrg"
    "mgcplRzr2ecr&WWK+M*Obe)c=6V0k917YOB@+XDc>a$jy=n+(fyBQm4b8SCc1$T$GiaR6iSrsEQj?pZ3ppmUZNveo{UMaG)vvARj3drGP-l4=2"
    "+i0uAD2^OXS&~^et*)ry5~GANI7`}2Mh30qItHv$K;^`w8q|e>Ei6s5G@8Gj^RrzAX5o}k`t_Wb?E)|dXZYB#SjNbOvYP?c`ob|xma%c6?8xdR"
    "=+KH@J=dZo*)x(}tq@uHtLK`uB!EWXs};=B1`(<ooiZa<Eu(H`>Uf%uLsQ2yOHd)XEu+$kRo3WF$5PlV4M~YS#(GGy`lTh;s8Ywzb1mm*v@*6t"
    "lJ&N%k#ilaGc8n9MxRtr+l*f{r7ZhuT0Yl!ZUq(9EGO#qBky5S>7E^a_-uErgq3JGHvkLbJv*Rzs?QJ6N}lGg=LS7LS94@2*@3Q}3D;->L!w-u"
    "Tn*>SqAVya21?5tl~6&qLTHqhTB@F$hJ~r&=EhM*&%&~Baw96It)Xl)E*V=nl?$=3)>SK~cVRnrO4=!jtEOU5(r`&xHB=UuRxu~VN}sP(tzv#k"
    "W=T}i*-1QWg@mP5ASp{|v%07xWr=Ubxv`D1r{V<J2gW6es6-meZo2Ar(=7fl5)WcqWKjt1lb$qY0w_J}nQ&r9nPWQ(WBo96=pnvoj>L9+(;5kb"
    "5)~KVY?{_A%4iYFrfCdL4pHvJE&hy*$K=jeP`01+>l_(ydllc)`>qW6ZZSZ2Y8GHY-KN3%OjXm9_@SX9+2KAd2CO<dn&_ibc9?N%eIdXN=&{|H"
    "i&W3TD&5q2yxwU03(J7W^fKOtM`s8aZ^O@fK+m43(<0?|ez$Qm7x4q!NK2~t0nX)FvsvP*>nz%3S*WWYEFbA;fk?zrcRN?>QQ@c>;j!+kwNT;N"
    "YQ3Yi!Kqd@O)b>MsA_5<KGOW()KY4EYwhDEt)o`$)S3nlam{4a8wc7{%S*sDAX#fi7lZ}_=4;e^$jCTqJ&-|iSAr1*1A7{uT69`{j4+i4TAFW~"
    ">wH45cKGX&`CIpr&(MXZt%Og|dq@1ux?MEtm_{u=i1kft-QY3!oD#lHj?cIFf|G2rGJG`GN(ez-+d&BDj%fl24L;1oX)`f+T1Tb@gTyT%^fW>f"
    "FxVBJ#lAQcZ^VU|h}-UNYz-X<=)SSsv=TbZycD$dCe9oHaKMFGDVjz>PONKc_~F(%p@tu<u)S$cnzzl`Mbp|wm_waqC%09UVBU9I`_04h?5Yx_"
    "l_m9O&aX8zGS~~dTwWNgXyuJ1&_#1%r}EYk=po*<6ZE;cZ<*lGQq~G))})usMeB{7zl+wyBEGfrXVHOwKDYMmlpWfcCyq{mF07&pa&#Sw&d<?d"
    "wr%fRi_SaA6;w_U!|_i~`sn1<*<jkA+?{%1abj^UpnZl0Oc+~sw^#4lgJCirr=v;#`fh3>+8OK(AZ`G0b$yohzuk6k%7yEUYPUyje{yk_wx`qH"
    "%}H-t>wum1!!3kOLhSF_lhghrxw;vpDD0`$4HbYCyTH7=8g+MpkqAH4xPm3UBQSw}Zn_SWO<L+l&DcRs9C*+^s=L1GI^A{T)dA2_C%yHPM%+^R"
    "g!DS_+VZA2WfasXx6kO5Ii)&%yh*|5Gab7jzc1))_u{;^)4sZRNYAoUuA}7JKV$jg#rmrA;zjLqEbHQ~jY|FVi_tW_MQ>K2f|XPMsgGUPs79Oo"
    "PlZC(^;u~ivz)7wAG<cRQK2TzVQ=@OH<f_EAZO~ZbD!h5yZ{!{vm3X*Eqg#DH6BfcH?!|ldb?ot?!D}tHg_8?b<ln<Y8EZNY3=vIR-P6)Bt6u9"
    "Fl4I)+eC)nTm&pNus?&iT)PB}P8{}}3gW|_yAZD;s9Ql>sak;2>OL$FMPn@u_34A2sQQzhpNxnX@tv%Jhrq9`b2&>+YR?Hs`k8cu`Psl^frb`i"
    "(-yb^3(8cy&Fa8d+AmjW*?ds9Q6>C^28$=q5my{B4YUgb8Bg-8=Izt99)`H6KRuB<{#oG;FfCZO#Au!F?n`i6tF>!JG#2OGacrn|(wIot$#`h$"
    "jFv)w8t-7jB1@d-P&TJk0?I0iA}=1>$vBD6pLE|wacUJ&u3&gALe{xI(62uz1%H6tUyBO^YO_*$();5?NHLQwZMN%x5>NSo=J>t1PW9ag!&H1K"
    "oqm3wn$ypp^3%`5wEL+z{mi4x;wuk9e~G_lhoFDru{iI{ix1kRBiaS>?=^e0eH8z!{b(Pp^Dz9VE_B|6Jl4x{C&IOtK)jDx+|@A2WODJXbhW|j"
    "`d?p4BzfH)VW{u*-vWJpWyCj-^4n_OLid|hx-2{A9S`RczQj3iYk1$D^uC?+&LJ+Z^T(Wi!!-UbhK7E3srX)^-<CZ+{ynGPUE2L#(2w*jpuc7W"
    "nGUb?Is6}n7U|feo^l-VS8<mX7VAJ?6JYPi=vJ-^DBb2@Ykz%u8mRWs$2T9|9B8})eSrY--X84if9zLFlrDMwX>GT^vAwpx|7JHUadgSv!F~?w"
    ">YV)p;CS;f%k<2=9jbVs#Ca-?OXMN@kUYmZdCt@B@vjco+gk<n`TEjr0rQ9Kf0TJnytnC#@l?FVvpMhI{nmc7zw!Fb?%E%*-wDLG_Tj<NN0U}O"
    ")BUZz_j<!-cp;LTn;#E0H#s`T@tUP#l)ZkFp>ha%w7$EuxAQS}iDqMcZU6NVmueOq9{tfD#g57o6YgdGma!;s=LwX!?AOuex})O2J}O5)uJ67("
    "+WGn>=6O>jx3hF!vg|Zf0S9D`ACv%*Q7W{+`v)KPv|5Bcf?j-FvsyCN-OZI|to!)!;LxPl$-Tp^{@&~U?g#u|S1vMkbZwj7J0gHn$=J~t&M$5U"
    "*Xg;w34w<?Twm{4ir};I$x(sh`ceKb)Q9|eTvWJW6iSa9M_i!~By}9G1lRUa$jxRx4?hci3NS1XMWwwC-|T%1PyxLAL9E3TVsRB8Dsd2(Sb*Cz"
    "s$&xG;_=;RWCZYL@@P^-HkJBWd@?^DN^p~O3XZ-TrKPKuY}}&$*SmNma%>OW>+t{_H$bp$?p?XoVs<Wz{@>L`W&l7zQ)tv)`?%e{o1|-J-|r^V"
    "7%SahCND7=%HEE{)n_{%wMW-?XXA7-=}-RTdLe0fS96ul9aT)^ICfsuwwv?y;r=`{=MlhyT_OB7OCR9<6ssK#$n98P?Q)eo)BsVhi|t0-_W9TL"
    "JvmCplZ)xa{l)b0P;9?!OIJC5y*#p)v3gY<=}I}dT2Aa<TwP4jZUuf0fZd$Q0{OIUWE=xmwWF}H-3%PCV$iMj=H^ueeIveU@F+#I9f2h)J-eCh"
    "$xXe!GS@UQR-yi1jPIrt896KS7T3zxHMt5jrx(-PWST;~o}~{jUd&{ys-P|`q@LvTVM?IvdDUaPSrw@I+w_`BzQ27jnf7LooiMuD`~^JRzzk%D"
    "KlSi`yP2YYf8SmOmj1fzKCI>(-EB4>v}Ivj%WA(+xNSE}QAi5E@qvD0$vgX(>@Fx@=!4a6;tEN1@kiizW~evS5&j*x|4VSv<K}N6h@-?<DOH{!"
    "162@~>GT%XiyqR1fj4Th?KZEZ>!;%Z>3V+4#Kri+s5DkJ!8sa^+<IH5qm9QfXmT-cVud%x-?MlWe0ND#U3Pa?Sr1hjHPzhCX0ndi+NtlXGC$9J"
    "RXgqNoS@?N0)|U;5v11uJy0XwLwP<6`#|M*&)0TMI2iSk`<^#QFJAML2}D#;>1f1unNij`A0<YL%gcE8x)dFOsy!76WfcQ_SzhayhxX5b^k@3A"
    "uo{}9wx%DmThGJ$%BetV_rsX}rJ1<8am{SZErblbnkm*3{Ik|`gae1*)GSbX4O|naX1U2zs#2zkGQDyp1)8LSCaIuFDrk~9G)HiPdwNmlpA+$U"
    "o_+V@?`(;2+QYcl=6w;29rm~}*=$dyD?5{h7cIu*`dzmEAa>d8w)p(K47_+jDcY?A<|a9V^$!O})IPT-qw8rO9cjg%IR%6M(amOkm1?3W;{pxl"
    "v7RD@wuD7#l#@rY-{_y2u$_xPDg%Fu);`AX;TC9~9fLQ=tDke89cMwZTNK=)pu)7bDE*^%dlK*B4^V;sn&SrkmYK>}GoRN##POH>Dzbn5YbNW}"
    "c|4WvT^Ai546pkM=K&=k%^%{e80+Buo8Fj#0{q$MpO5vG1(n8=U)K@mq=m7aTAm)XQTcIvRdJ<2=|fbBS&#94{p+3xX1<h_Qukz;3D`T&l1UT)"
    "Pt0XW#8LD1r2A)C$Ul;hf6lEBv4r2BUre}Yl72Zy^Q~4DOYS^~1(5T7(e&iBzp=j^DLKn`wa;}?(M+EO<v>dTxiMRA<EqzzHAi2!*T0(77XfK2"
    "-Q3Hld1=vX83JEm5fDQi1^7?sbRnCu9UHJTv+;3k7qEj=V`!!5Ojc)-*7i(R-fT;qbk8I}$~2FWqsloiUOddfJj}t=o+XbBkrl=9M82vW#fg~2"
    "7g)!R;!`}mp?yIyd7NBKUc7*QxEP;b|5N)l_5YByG>Z1sq!0abaZQ={TuzA+L^@7y3$Vj-sU9T<X<6!*ESuNL!6$as%CWTtC?0Nw%qu_K+DcN;"
    "$PiWHX<{3|^mdZ>s+z+sxz#3ZIR^UeF$XEyEEPPLZSN<o*XI=H_4)aX-b_w!4MTpAV$Cr92Xg-h$zbCLsV8VWIh;I#RB+Qz@6LN4B*!tA+2qLq"
    ")L)|r{o8D?25GTG(pcsiU~G4dot$qwIuTi?BhzPMt1aqya{=Dg2fh@|qYwnk2Eto~8u=(1)qXFp{RiW;V{Bk7M&2%_sb=VLe{_9)Gn2$hG!cj5"
    "s4m`7!(AoQK8)+h^fpbd;FHm2eb*-A^f8q46lAk+tCjWxj&FhP^Xcu!<lBoEpWxn|A+bs0ft8;Z<X<n?nqPhxX8A$7|B$N(_)`+*o59stGEFeh"
    "-Va%DeI>hW8J=XwhzEY7l)uEcYaUt$Cr=+3NU;Wyh6Txv>RH6}j0?)W%tN;4Sggdk3EBQk8E1T(#y?YYcjq_#SOgP)%9$%Wml7Kz`VoIiYd>XX"
    "4Koy8$zV{eF22C%iyW8NEx3-a6g-QLzH=uCT~FU2C3)`<&%5#FBPR$tj*5av-{c@whgUf`kst8VA>ObVg`vK@!jU{%$EyK6<v5|wi#8p7l#Vek"
    "r8+(@`I1WU0)are`fd&{;<5XVUy6ABtbG^n#cMMpuFB^SFLBj<y}D{6u?O+{=IidcjJ@vJwRy=S#XB*T;*<CwuEkyVE<TqpUn=nlzv2V_tgb3?"
    "9e-$k;u-x9Os&Q5dFrWom*F@Qso?gCH2&UOYs!-re?FavGn;PO^n*@+Fy+^Lg>BMJn>MNVtThs*Vtm##kJl%0+IkQMPn<R%1lzhYZCzz;U75D7"
    "Oj~bLyQh#jy0uEq2ex-rw0BjscU81^m9=-(Bth2r_vy#*VwBd_Ru7DY{4V~|`^No06RDq+KFg)LQ@MJFKbe5R{poJUs^v5$68{%Bv3`0-dNwfw"
    "SNQqVn#zo-c8>~)dkXR<@Su*mJMm4!P@%QmutQysw{2eYCd<pGV!fD!b$DEsXvCZmjE6J~((4TAb%FFcLwa4Bzx873*2Ph5=m?~VebhKHwo&U{"
    ";|QqUHAYP&kBS*yFJ^c>qxdN>Sc;!&4DT9A3)LQg0Y6FeUE?8}GksLVPMSVJl5@#U!6iG-&DwVSPQ1ea&AhP<J8zi5ZTsA`x$@)*UX^33Lmpn&"
    "pX@#0Jg%n?#`Df8!OMCBDR{FQ@4O0x@;nhr!Gp!TsEXH5D)_0M6uf6C5WM_IN`W+Q)l|II(q*~e8;g(!R|CO&ltSe203eWfy!b}w%Wim?o#0(Y"
    "O6t?FJR`{aW_ZgDngI$G@?;<{dh_(rK{SLuK-map@JcAj1N;F`6!O9*UJ?W(7=uFVN}oPN7B7Yoyt#}guQ@PBK*{N=;Q-|YBIG4bu$WMfH%KYe"
    "^BjFF(G5ihDG8q$86D(6^*KPo%DyKe9%~E*?_Ua$!;_1^qVJp&gy#K+yk!zOlBXIuP*el~10L%YyaX-e9m(hqZ?HiU4RuJ1Krn+B_n;%t**prV"
    "d|sCT93Ua@3FGtuk?)<D2>$u`)Z8Uq#4WT!6<A_Qx3;fgg<M;8yK9+bU&YmxLL9__@4NmB7?I0vqqf$>>J8SaK!q)pNqSiU$9J+ffzowOUO2wr"
    "eHVZ2-JLYP^<MK;W%I6iZ~|@owWpj;tD3J*;8F3sYh8o6-!-qH!%<nE-Ydf)tx*K-9EJ#%>4*4Ji&Z}X!Bs2v#QWabi4nASSOjd!L8_If)Cs)q"
    "=7%ilGTGu=6t=Hs8p#F_%nu-1JOF=Y0KOf7Gd}>gIsn_D>h#PEWu~w?vYEn}fzFiLaa&c<f?jzU%X;@`jo{)+%-9o8Pa<c#(e?P-Vy-hBS5zhA"
    "h%(15I~gAxh|+3KMp`pWbP)gOeJCh}mG2XCnm%`!=D9jaHa)=b58?w*=$!`B=Tr+YCM|+a5SB}rG!ytqPvEDFfi(9VG~ek*5cr^F9zo8D<l6V%"
    "aLq(w{S&&oWwv1=@3LF%vinSzJJl|CiY`ahE=Mz6eqWha!!23YEBU2yRPrl>s+43S%o$`Y<Btk+kTncvFd*0mdz3h%P($ybhTg9h)w=KX=P2Hv"
    "#BI-Mwf%;E@iw@g)Ex78xYMY;Z?^sVa>>$dwq;mAdcT0|KG!grSvUSwH|{rTs`Wc<_a}A8fZkJ(#7l`-SG3;`RJ^Y8?Ez`Rl>Y93*w7`#rw7DD"
    "XJ}LZtA?`|^?#F06n6i)s-*j4@gvXSMuH6uZ?+PMcS(Ghh}&6L;Zxx%94fd63>?2p;1W3cqR!BlkrVM6fk6C>9d2X5%KIHp@A>dLZevON7OUkN"
    "FHUe8`fq)?c3YlxTG(w#1G^nU#M=RQy6uv`-L?<*bQD>&?PLwQ<%9kA`M!|*^1k|eF)UbS4?e*oX76#e+-|qoe5~&^<NMy@Nn@zr8>WAb`ah7&"
    "zPGa1fSa{f-dPR2VoyAZOEC}|VoPj_REi}-qD02`GqH0<E;d)4`qy0B)e`ijcX^W46km(=mt}+AMqZXj`ZoFfmV7u@n529hSWd5`+3j^@)#kp8"
    "(E<dxcLnQwY*I?6x<x@;+n3F;tT!eqzaUK%kSuP^6hGx#%w+6zcWtw~#n!V*&-#<aeZvUZh25fm%u#txw+gVZpVb-*`}#EGiw8Siw8La0=HKqZ"
    "?k+nEx_g`<sKBw?dvZ}xll>pgLC3Y@#&L5`HuliTU(oTdJv}5;DA9n8*@s4)J$0WU`7@&^p__rWV|f-pk7)0inzQ42%6asX!87ztu{RXEY|jpo"
    "P??vqiK!s!M7F2bQymcPZJxxJI+}E!M|3J&FBjqhhDz*k>ja22Tg;U7C&_(k%fv6rik{`MRgF{QBhVB2HytKPpL;@*o15F~2mJ<gQ|}!HRC%vR"
    "UbU2&wI&v4#~*4#6xFTA6^C$U9T(26@`Zh)826OmJ)o{D+JP(iO_5*yFl@uSN_p2*DRQz7<vubyRc@|-)ZjAIV7S(ox#8iVntzt%Z&&iuWhG5F"
    "cj6u|s`Y|~`4RjCK<IWF_E&$K!P9B|i?o!UavJuRm*exc&4&F&I`BQ&Y1m(0h!r?8YS>?-ozQFOzj#)>$+2O7^@X86*BkT8dv5vlf`<JS`XX|4"
    ")&83MxRh$xU*0Yr1b*1Czr4Y#BRgKh{xXd&vcCQm`eP~q%k?kQGVoYm|MFr`^x19LU#6W-!2al8eP@{G5MKW>9r#hh{4m96Tf_b`t-^@4^{-HR"
    "e|`_0!Pq!x{mV}JB#Qmjm*{%F9t3~&6|i2^Y1m&5TKc-v`d8O?buoU-C1#<<&R-4@emhB~e>o)Hs?@N*?9^%8b67dxH0fVXTIBegDE-T{>ncvV"
    "{^dkELC0^{UtXRLN0n*)%ZcoS5yzl^_3hQJCanJD#Hv7(M*nh5j3zehuO73~W7NMKMI=Mk*T4D(*N$ck{i{EOAVapNe`lwnBuh!zHZXd3gUkQ$"
    "<$aw$tM`qE`bIolzBkKyX0<ej`Qd^4m+=rlrIL;KetD=hBJ`zrY`Uv)pm&^Zyo^UVppJ2F#qwX1>Nm$~8v+uW88i2ddkJmy^lM<?9{e+wuZHoZ"
    "Hi-tO{Yh`{q;Xl=ShZ3r9L*Mr`_=8nux`dPG=!i%lXYV=R$^;4RxVWKW_*es)lnMH_6FnTXH%;G>f*jptL>mpYqQ=+Wpgu+kZ-+I?yLKi`vx&S"
    "<wM@dMtt<YPd*CX*)_ali1o-hxYrvT?s*Jls2_)XykE`V*#BdwnX8m>Z@KN&BbjXFk*p(H&T72(;>F%74M>zfmieY>K7@9;fEgZ3oCD??)*DAK"
    "S~I#nu0Fg%<_fww)ZHASZ>4Wfem3^EvAq}B#Cw&uF)vlI%;$Ex-Avql%)(8V@g6sp^WE?WHo6$tv@+>#rL-9j8lY$ypc!8_hELD5Gtup2g&Qc`"
    "SarJ_3)-Fl6>aoV^ERtH3p3M+JeU0_Z64dF6O%QKdF~F&;~(;M{CVx4FpBc=4NqQTr3xGO#rTFN|N2)YS%$Ec>cx~?jn4Ya0zf+MxuzUWQod`|"
    "RCH{C$-Wrd><oUdUhmFhvz07w&0usFV{}RwD>?C_s8ozEpPnJrM3X8j9H4N3DICm^Zvrg6!7K%BZi$Es;ELKaq@0vVX+aiJGb@`XXkJpH>7-0k"
    "3-ByipF!<ZQO{<U>6>L;mYDOfqMEP>T~_SBy?S@pfV=;QKiw+rOFTTt<S28QsRL5F%lRsD-#)#<&)@{BiP(tqLClO(b25gKLL1H$siLSZwia@-"
    "t+=_6DQ)3KW4OA7g+=#wDc)#2F4vguZZ+a1v57xV6^un!w?w6&E-J_ixXo%o{pqq%_2G)db0nQ;l4gYoU897jeG>V1l%5z$Pkx8e1nMR7Ick@S"
    "7gM}~U~?hQmH_4`KYX6@S;cq}w_BWBburgayh!jYJdBBg@81;WoavB`_rR&$w0o)s@y6_&G@Bcu*&LKEbRgkRuQj#B5}wC5$?dd1fpZt9a&_rd"
    "Dp!`U(j>B5-;lK-RtJVg1)le^=Pi25j0rVk<_WAx+CZRIc(lF0Jc%>rD`jm8ScyyZztE-b>1~=^K0VWhxgg+*ojpAILwC6UBfa=GoU-5h@Z#a@"
    "cemmz*)Uz<lkUt+FPaOw(L_JC;{CkpzNz}8)%Yy^2KCu-$@y`~VwNtlS+dJCqjIRSW#{NJrrcbXRT0|299<T3v}vYj#F(6(FEd9Y%-7~>Dqn4`"
    "q@3m@J41sK^|EKq5D2x!8N%<NIzz-9Zxq8Andut51PgF-F3XcMkG@;P7VYGWvdKY@8DeRHeKz8R6lO2@r2A3sKy$VSoT?2oqq@?Ssbr^RhGduZ"
    "%3$QoU`i7*S>OfDS%6ecdVV%z&eZ1WMkW|&YqKIg64QXvyQ|T~IGsR{bkM}8yCpy;60^Bg&ls44fyLj2Yk(0w?J<~=N<Ai!bTf|gmZ-2cXBywk"
    "lqXnzqdjpi#%H?4o(WSjt3R3awwlco5NqE?;hN2T+1;0`)haOW>tpmHuVkyRyFyp_%SHgdH_!tpW(88BX7`bu&ehadid|W!3%F5i4eVc!&U%+G"
    ")Je>RqkK->;(Tv$ItHg;9CHr!t`x`hrwU+P>58bNVsr&WBo6YWVU*2P_P`tu)RU)4&Jg!zg)eSr1a;mkxG#TodV-l+_$libFaB9$3|F5M8G_2("
    "!%X+6r{i{thZSZP&CBY}FD{&qT#wQ3V!Q9(w4Q$_TQ`Nu{5tiotC;U*XYlmn@Jr8{oOn4imn`8-=BE|wVjg5>vVl4qM}Cfx2Q~7{9P&9_`S5{i"
    "0myH5C~Nz9Bn5xMjL-(=9NZ%897w@I<IE7v-p%lM-2DnXTls3ZGJGjt<#s6@-@STcxFWUde-77QwYmAE&AkzAy=TP>+P?7Ntn1J5h@jI}q61T3"
    "gdU*yJxXo>Df#Gs%)V1{`N`dmm~|vus^Uss>IKN{US_&w5NqXWyunMorF!sEW~!17<5o;<n*(gU+yH6ux1mynQ8wdqzOjP!-S|>p$&wWZzP7cz"
    "!Iz8~sWchh#=QVk@a=y=+Y_Wg)aLhaFnZ;+_2t<rZ1cN2?LdDmj^CVi^rurvGE`-qK(;%g<DxY5@f5kN3FvZ6<Kry7_&sgucl=q3jV#4-#X#z4"
    "j~=AC%t$k!*DN*+X>{qv%K_+uzd2prR_XF~o-P~9g9=^p-u}73+^d**xm}>Gl)r2cjn*KIY(jFi!oowyY`LO&5BQXe)JA64(hlmvR)9&nx}<|("
    "OZ6u$7F$Bg?xwiZDR_Rj6;xEevw8E@h}0S&d%m>KCDZmo&MM;@yVbg-1au~y0@P~a5BEarXrs)AOfA;kS{>>#@?~ru>!x#+zBQ|9K(*9Mb}M#d"
    "qqfy>S{wD{+D7Ad>ebCLe9-$}8{N&9mzr>wbxSdGBt$=F*10NA8d%H*0`%BgN{=oZqNt9K=M?k^^YLMHzc*we{x^x>E+)cnV){48!of=rCN5E>"
    "E-Li+9YXxhn15@U7uNeX#xp+{a|4Ksdo6zZF5ssX+=l)_hzxz@hXE5ohaZ}?MQ#1LQ&$(bZV>3NTsfu=zfc_LXT?u3`?jRbFS>W!kOjW)IQoN8"
    "ri!ajC2BZ!U)}6+tYSOMqFn@;dYChoVeXzQ9>6QY0+@!YEY}s~*a1plynd6l+$!THyzzY2?o5_bhmrV0--@v(?Zc%MeJR$Z7)h}$#i0}fDGsFg"
    "lC|yg0(J3DifhFx6>M+iY?c<xuZg)o>8%u!EyPO|^9)v%In?xH_6Qn4JsMs5(8qzw&VjsoM-(5@$^BmP5W^OLN3D}b7eCYGyrj|gSE_Y+^sbs?"
    "j^oYdv4M85g1-vX0N?fDc~nixejauCL>HtFE5EPeJs!VpxxQ?@;}%16z>Ww;k_T|{lhqn3ac3^N8mjn{?DbU>g}jFCPVrnWD{afw+B@*Le!;&j"
    "c~90*!SR&6ZHYxMuZ2`IPrPew^Ca$F2FTrIWl-+-tpGzN>)kJsL+FiYQLE;idb*?~f-Ek*=FXbh68*tGk>`b6w)0ZDho)G*<V*3vvnZOph<ES{"
    "Bm^+tMn?WiSt9wG5+9V9DzdWz-#w@}`(n<Cc%5hOrkKB*M0`#vd|wv_vl;JY3Bg8Ix}Beq*i1C{Yq{Gl30~KFnM;{JS#piE+RO?@m4b{VT*DAk"
    "r3t@ekN1p{2{%XZ6rpx5?9A|HPJ{86P~Hjk@N0w8U|#<FIv}CGX4X{Tx&gw2-=1gS{ZwqH-TgHF!lQevg)|e&B=YQdKW%QOA}>L@wVj$93@?*d"
    "a~|AU@m|?=JZmqqt>v4MZ{zo>8F(U5Sn1!Z)wNsv<!%tQs{MfEbW*!adhfx|+>@c=+1z^fZzy3Y#_fxVB26eI%lejWg=Syc(w1|gUAiJknxnx)"
    "Ef;z9l~Q@48ZcM^QsgbybY^`ep~Sx~8h)DH52LSINaNQk+XXb@p$m{mIfh0z>8hD=UZkJ_@yyW{C-#i6#icB>^@N&hQD%ITY5}}SVzPq!DkEJo"
    "ohESFhPP>dvNE5UGk4av_p+yHsE>P_p1r(D(9yhLB>z7b>r-W9UWwH{r`-qEgQj|^9}M-)BPstmjWd8{lMA0XgJ7)^jD=|FL%HdyYIm}(FouEV"
    "V`Va=z63$jK&N#0q0B#Pddw3N%UofRRT8ylz(B@-{YyhN-%}j;*U^97ET{pUC50~3IE$8RI+NISrL0sHrA}7r=A}+i>gwTOIa_sJ?P+Zv@1`qg"
    "P6O=euJ2_{Y+7E)w`q|}KB)LgiZyUK7Jt|?8wvCx(t`3!g{*%cX+O{x7k}242(vGtfT42h0#3-1d4}--Elfr^pcXvHr}_Z=W0plm6@gyI!ie$!"
    "-Fk!im5c#V3}odciN?j#qbknVB*u{;;0L?{NHyX$QVEHdv7_hXfU6>}tkZq?uHpm9sLcVmWW}LemzFn+>boK;an*Py>)nwmB5Wfn3LU&NZTv@Q"
    "51vDt?GDwL^b`}DVJy(|7c2^pN<W-e9QBI)&-!tYQjs0Vh6|O|%pSes(LWKzV<T8S-~n#ZzU_+wyjlSETrgwtNSO%ra|6?S4ofwr-O6i6Xsl(P"
    "`+8*wxgk&Jh;47(Y_r@*<9*q?fsu66yH<QS5uXiIe>CbHN(O#6Qh4+?YPC|C(cWijC$-N?%%TuCFh*1hru7nU5B<y`!$I*v_!g1l@dMVVQ;mq}"
    "m2oBp_-a?O{rIz5u}|51JWLPT&7XfZmKe)bdTm>$WhqULljVTmsDLRJ)%<v-Vl|1DO&}PAu0(>@WqsfDh%#y(x)+eyeJitCENX?hZw!6f--{do"
    "s6*=*Z45u~Trn@6;5L(LZv7em!EQr>jZ#~JMoamAeR6*BAabi<Gp!TlA$qu(3jMltbp0c}1(k}uO=bmPEPIb(A8}k43vJS4C4O=p??Z#7$bYF`"
    ")s9uX#oU&I>}v42mTHY#o!Wo>E7cl!CV~n9G1W_XXe724v^F)^)<)KYIMoWCFqx@dXZ8#u9jo3?)uaghQ5&V0<*Q_Jc`^Rh*Hoyl6y+Zmm5ck*"
    "A?(^xv2)g%8hQ16!<Kw1VufdN)+M$Rws7;%V|7FQrr79houDcgntaRrV`j117fF>J^Qqk+U3lF<!Tryv-WjY@N~gL-L0nsECNulc3qX{%W=fw1"
    "oK=eehzEKH_n^FcJDuBsKHIe`nPI2^vZMP8i<+t4LO%-~*REvaN;dapW8ZAn&K2QU>L4cfYNyrx)hRieZ?OiN7Mq0)@W|Ie&u!JtBB67rHmf_e"
    "FHguG?A+#p&Df?$JYSUeDrYv0kjMy9ig-T!Tl{sYm(E9S<}M%3sPLJ1p1<@ffM+@Ea+b+1D|~kOcdT~#3vRnSDKXro<+;lf%XXJ1&vKqUH}E{~"
    "UC!<PuQK3Vx#hxz_2yZzbaF@j#*4y*oA3AZ=KIUa-uvN6Z;x-A=Jwd{@rBcZ-1tL{ZvadraqWLYBr&JV5BW^kFq_e(N>FaWVI;;36Il(n?GtR#"
    "iuuZ0fq_re&>hRwEB@8SlfG;u9`?p1UfPwj!7g!(ddE6SaGWiQSTeCl?#b9*Sh6dd$2!P$nO##vsBAqgf?a(b?ApWMHNBEGYGnk-XqMCOS~l!t"
    "!F9;1T7glo*(y5lwZu{Nj_La}FQo~4jVm!LkS`rG&&IvR)sPhrv%qB4<@=?;*J30^<m)*!Md&Nj)0~X`Y%=t92{Matjq<1Mas&&uFvrEH3Oyux"
    "T4U|Qqm>0t{DNG@dlePqSeBLEG0h9ftIlZQNZ5SGq6Jc#elaZD)6`^ec!}|z<CCt<ir>lRH7s0{i&X1cJ(ci+bzIFjBgyi-PjitPJzq8$_IFSw"
    "7`Co4YP`#TUjwAnp)d{Kt@bc7tes`Pl`-7Sz!RTHE%>2trSU&M$s!_kDCx=2hy&DYZoT_A9Wwo9T<8;{!adbI*6}E$KFOD+EDJ~FDGnNqeUi(0"
    "R(+)?{UjNS0zjU%T+?~=l~2Zt%37S8AWXQK>%P*pjsIt#y!;8?-%#m5j!nYR>ocx0G#+4Hp_<Pvh1sx&>N!*6PQ~k-A}Ab%PANxE%AH!(^9*DL"
    ";P|9ooaeF;uyN&tSQhOXSI&l&a^t&M7PXCSnqFp6E#2D70|rt`CC5cn%OGHHy+S#zsTdP_%n$B<Fpu<^iyf0X%3beH)vA|zFJ7!E2CEt$K&}tw"
    "agCHa)&VQitUOtbZ3j;BzDOI<v2=wKRsdI+FY~F#a<+2qIXE46$RL~ML1hn4_K*j+zL2{zC>_Aa>Y6ZBR#bG@DTApBm{S6C%V16g%*MUOjC;W?"
    "VyC~zl`ke%V!g05i+gQk9FiNoV_7yTmt?jhg$Ekq(ia%a28VpNr{3LgZ?{<uwTXIfH&*GCsHDofrcTw|LFVpWX)D5BhS;&D&b@KYbwZRAWvtWx"
    "A71}YX5Lp%e)IMJbM^kK*Z-5hd;KqK_$|Qe|3e!BCUY;je}^pYVzT@urvGL`z~p~mL%`ym{?^1VtoI*p2;g7}p6~zOzEpD?J#S0s<-sg&TCTn!"
    "<l%fQ611lY4<sdM&3~}Im&_*B^48X*I0SD@YrciA>~2l0Rh@azyE5B8w3Hp?)>~YcPP+TBaF40VjzJP2JLV=L?r`6iSUCAGrhYX!%e#8-rcUOY"
    "H?_@F-V)3HmScG6ufdcdGQu^j8Rz4QvBEgpjav+~IE1iQ-bb65D9Gh(9t5zu%b;uD^<K%|9zQS0H}BiU_S+@yq(wpFre`3yr*;Yd?a{kfjp1a}"
    "`+EPct=>fa(J$)*`)+Mp_h3)bu`V#8A2ro<8nA1ZYffVwWw5Akv?Ia`{beIQ<aSq*2N+7bX_-^nK+6*b)nu$&j5Uez&;az+#rPiFILWgz+_3KS"
    "eos~#QIx9jx0fm_)mW;bIfFnmM~*|M=FqJE3XR@aR_31t?6POs#WYe{bB^TP2D=%d+L%di&Fv`J>}I?4;Qs12NcT3F)6Jt!W>-14br-8-zOCB|"
    "Ekn>_`n@K8Z}xZZRx%U~N-~2*c^qq7RP1SHN(?Lm`l%#0jWsuE5Hh0{*s=E2Vn}fPxLK*b^sCzYWW|IEW-MEq+K=CtC7k@)jN!;*&5(Oi?*+Pn"
    "IY)j>z%y6epZ}YC#UYJ98`e-T+s`lI%e|^@6i?{6*H`8;x!1dKU_Y*9o%cK0uoj8gLcTuRfY6chRc&$g8IYh)W|HeB`E2L&i218aS#)GwzfD*{"
    "*1FwyKGX51a);tdU&;x-%3O*E%wB3RDq>`DWHYV|@|R0mL;${|Up6d|LJ%dspBKVS%HZZnR-Mmt7*>CQVZq+}-`aZrM*i|N?*D^*_s0IMp7FIt"
    "@V~Lk{_)@3W&f!Cnc@s`Zk`w2np^PA?(D~EPfJ_1%S_iDf={vy{ExFdI=_K`9%Oz4|6p$S{$OV7{xew0TlW`${AO25Tlb$qQr)_b%z3y)*asy)"
    ">1HNySxm@QJZLzut_J1J`wB8!Us0KnWsQrH^~7^(@ayyv$?zq-I{iGB`gR}vyel<R>Svlv7JQG{2HeE6R%3m-cNa{(n<d6FSB-i(YwYVdmwCRD"
    "-KD}SKQ3Od>gZ-&UuBRNBQGyMrjoMn?3ZA;5l&V%|7R9ZY!={67Ou+$=QGEIDjmq&)oJeE%(IpZM5!;SsRVn27xv)yrH)lJwpK^B{X;6y#@6yk"
    "c8|5;v8U~ir=_?wh^5j9&8Sld-O|e|>hGnPCSfXH?i+U+D;JNw7~;oEBBMQzWIZj|B71*&`ycO-HS7A^X1%doyjhPNvS3&3@pGGM_YAlv3PWG-"
    "UY*bEXPNx+?K=04lIXo6Ap6TFZHt=Sw}-z7&ChH=oq0E~NrQT1CR}U(Z5|`cPes{%GKV%kY4+MMdig>@)?l%S{C(^I%L&b;#B8zAZ)YBv%bDHQ"
    "ds?UwkED6Azo!G4po{()U{yX<D8a*%38ZeDSK1EW<}cpo3vHoAiEo%kXMLUx7fbmu@#kL5i|l=VzS*O63hY<o&ByTK1ve+m4WM+T6$4h?FWjQ^"
    "rLvEtgumGw$Y=1sT9TR);tQx!gAO|u4<#ypp-D;}CYkB1j_0Y#sxyR?{|+H11tBNDO~}bYLOwT8-J>@P2+6)bJ^j{{@JmS<vOJ{rjy2v@Hg~<N"
    "%)+(a>Fd_T>@?ZfyxB}N(3^?gVU_q|mVmdCJHSS|o6OU@!182yC)g($f6-gEzL+gr{bH+Bf%Ovx`xf&^Ke79^q$rWuFKyW>8vKv&AN(EuFJ?<v"
    "-b}VF?921p!Um;nVYV;Mt1o6-*niX)lD40ZQ(P-O+_%MhgqfLIFhjAa^z=OEJU0?Ma_6M`*(gA+9=}!zdKbRXfp+9_%g&HncJB0+oi+7eZP_u^"
    "%UgCnD6?f}V7KfHxn)Oh_Xlih#0D^z1_nzBvS+sJ3{~$=H3xdj&IdKWWv3|rxTySBTXqI|@4v0SaLdkP)vFMX-Qrv({KvSp*Kj&3kMUk(C>~ei"
    "R>yfIS2T;H4>z^P#<Xm!f0Voe$KL5880EItjYzI%dfK#40lQn=*I%l%<sj9H?HiTL_>qC@ZvH}T(7M!6%IVf0<JzEkSzmTUR$aat#E&be)E&l`"
    "PruVrvuH`8rN`fI39YQ?3NVRn)RET{sMO7mz%y78Z<&+t_L7z6W}~*(8rGM$Xl+?+-Hj#<Cu;)Lws;{QgQx_|FZo(3Uo5m)kk!}*8PpIHHsm}F"
    "8?n2BKRoz~jJ6NwZZ&q={woZ1*h21J95!l~jmwtPxP*Vgt5k>0xb1a3@fa(=9V+F9QM1$b8^f0BWcTk*{=A*mRCCxE*7fuUJeX4(#yJPn_L`4%"
    "a)B5w!$t~Zq#_p#RrG#GmM?cL?!&r|?;C9?l~Ar}E14$aTDuc8?(0oA>wwO@Z`?2YLEG_5Xiw!cm$-_OgE4zr3YO*8axH;Y@LxInuGfmwP?4kU"
    "OB1FlOwL`|-CB+}yV*PPJczW*huw0_Y&Tav`lyv*F&SgzTa9DJb$IV)jAvSv$6cKdH==bZS6{z)!6?e+vSaog8r`Ph`?7V+R)L*w8T;mPk>k}F"
    "!?<_cY@RSa#gNiVAgcd$Onjo*M5eiuf|pX1dtB~Qu1&Lzwu!VmY?)a-GS)rhg(rId=)gYl#S4!I{7X;Q`RE$h+J1AXQ9G0^{rYz#^`sL>?`c>7"
    "I<TPIk^|s(S0#r)UzIyf;VN-2e{-x)Nl`L~W|OQ=ckLpyFB=2d-7qz<R$_=63>9kGGvBQg`9cG)%2%e6T+zQe{9|&=j&?m?X4s7-os+MT2fUV_"
    "_d@fp80bo67nm1GRxXszu9Jp+SZ_f<>rcm}T{D?^v?r}uWKE)buB0>q-^y-@vEJIp+Hvz*@g0kJB%r>;`cgLEnv;1J#89|eMQ2^=I&US|Q5-k1"
    "R_EucOVOt-x#-OcJ*1qeD(=&kzF>!baea0>;m~X%WHzr2*+Rxv9@>pJc?LR_C#^kRDcImWu$WV1;2~aWT=KE_a$Fff=^7>FH}ffS)G|>C?x=xE"
    "_{g^<+WRec#x{N>8;|AosY{;e!ZV}#tJEt7+p>BuVYX})@|~LZ@LO0zpl-Wc^x|iLTdjK604f4*@`h`ZYGw7C#a0I6GjG;KwhMHg)LAWbEk~vM"
    "w9i-QR3cgX+4{0yVt`Z?Yr9tI#UhlGdRP{Q-x7miCI#8orS-=h&8H-b5JJ}OT)Y7682=MXKEF;rh#fDxH3-bt3ehGB(elulrJ1)9iJZx}n$6HV"
    ">Z;$O>`s1MOb0{W2=s81-d<d#<7qPbTL0@TJx}gN)0II2wv;RElTo}~ouimj`<+9o^>Q_b)l@mhg|!o6j4jpf_!wuaEfoe?9;|~0tMv6j)aqC2"
    "7}tvlI-H61(N3JnQZrYpm`w{F44hId*6g4u$FGm;LlcbO(_2$i>cG-4f&1B<Nd`2uZ`&+DcXp>-=@KKoV{XWecYD0Gh+8`>LV6vQyzat{PS4_="
    "RB=zT%{5i@mF(_tf!ks>X)M@cHhgYVm>ssXGd8!MRZq@bE@SniqluHmu!n}FQ}~?WYx8r(&<jI9Lvz6+erIl=V$7!ql%aewNJil4LH{%vpS4G&"
    "!exHLSQHbY-)H2#C|ekYUxt-UF4?_C8{H+0`en>*07zmvVj4F1vbMyVFoy>%X4wpFuk2Nq)?LXvt3`Rx#0g`#a<v9(spT1<l{pakG&Jw>;w=tG"
    "zd$UAn{5*ikM+zP)Xeql5cMnUI8EB5(dV_@PsI&@dY3E=znLx}tJxI!KC-?xXO5R^@Gu&;r7yd!(>RN@wp{zT&2RACjgnelHt34nLz(IWQ)N1}"
    "m44g34mW<LO&FIi*Ud@67$8r>@@2sBo;G=bu*r#NI3zb~1g3(LIx@Z5QohN+12bCCP{ZP-+svfx=}BwMbi^{gja1FB^2D(6#IW+D%*vC3l_v{X"
    "SwmErc~U7}c0;e==1GN{CuMFvwhnDE-IMZkGY-93W$IMUa`oo#bM?Q$J(J(&9**ySihm}*;-5*0e>#SJI?Kutnm)?WHQ=lo8*Oy`4IU=HJm9ur"
    "Zxd#9Axw)fPTT!^wwwGt+Y!Xb{A5y+dCf4{?T&@ii}f16@R5DcrZ%MBIZFr0W8n$6RO8EX?VN`pmg!U48~;W;I2}*;E+0_+@dQTB^lqHKaEwo+"
    ">c!zT8?@CY*jSdOvuJKSDi*cuHi<&}Y@6lFY<}3*=H1I-ajgnpu2u@;;q09&hk6@0$Yehsy1cJVcr&l1;aaM~3~?HVS_c=AXZ;D7a>nk(mHwu^"
    "mMnckWBJOclhvXd^&Do>D__J_f|=A!#G6*iKQZ?iztbI^HP=e_ubOko+1(RXkY_$3v!{0(4WuZ4Lq@M2<uT7o4x~nl>;b=pQK_mMM9XUVfNfUV"
    "Yqc0)>(;9^8u5WF-c(?UkE@f+-Dle-nw~48f}`mRa~!a9y3gYn{Q}3RjN{4dn32z~<VMfHm7LM%%ltNwDz97JVg4G3G=($K2g#0`@uHQ$%uQ}l"
    "?$xW6Rd;d6Ccp03WKqZXUL?mpdA4hlzwg?_bZtS1^>r3vU2U~p9sP1WGR*z5jvw9^FL&FD@j-hnT|2O!v(i`LiB>zTw}Q6)+Lcx~?VtqE;^l47"
    "I?bRAq5LvP*zRbMT03aAr3ddzN8rlMc)4G<_cX)nm3O*!;mcg2VJ4LIzpN9q7wd6H^{OXivmv=vSI6eddez^t*$Trd7kF8LZg+5Zd!J?%Ghb{5"
    "VR2WS)^zWa_){XjC-I>wChC|U$<l)!z($|+FV12s@L&Y1SSIDH?B#8icQG!hpDeSgl(JlHlvEOZ7%9_g&MhsPEGrB0!zVNu<<BYSnb6YI-PhyM"
    "W1jctT{60uK4ysYd&cjHJ*jO!;%7fspVv9RP1C;l#B-5{wc|s2GfEz}l8f<tll|!sbxIBYU<W})cba_bCwJ3pV7nL;11J+@aD8=i3;%|nn%2H*"
    "QE>BEA;dLO7a&HKP9LV}nDz3EtD9j$N@eNW+w0r@&F%Fx)f1f)d3t*>nD%#$4vMi{Op;SlKAohu_tzJ<Wg?EJefBb|UgX%%Zsz?df&+i#^(!HR"
    "5@=x&WSJyGnqy;tfFHrmQ~f{rdFer^y#Hr8ag`=xewCZV?O&eWOe%#JzbH!{o-G?Dw`Z)J<&Ca?+(1OYC3)LJ%+YL~1^aPvHXY8wRWj`>Eo(w7"
    "%B<2DQeR<lq)mC2F}_AtxtPkSR9oweQd+-D%SBBeOfA=#JE~gApOF8i7xyJ0tL%0w=I?Hjegu17--3O!&Xq4d$cL`YJ)6+XkwG)jhmm`i_LB_Y"
    "KE18*|Cj=K+doSos<W9l$=Ml*nq}voJg;Qz-(BTX$S;{EBMbz5an}EKep6_>ax6{{(tOA~iH{TUHqoCT6iE{Q_0&zEZZ>Jp#cz|$uxq$_sr#nl"
    "BoVg>zn=IFm6Fn@4|i0S=7$ci()e3RU8hc_t{-mWZ%GZNYu)zQ?PIv{jw<D4ULbR?QrjC__Hc{EkNlsDAnXaJ@Al1knk@J9;+vuTq|i-w<EhG0"
    "-$vJ`Ajh|)kdxf^%+y<sOK*EDv)I+e1L$kFLxQ6D>}!QINk>p#?7W)|=<d`2>-JFK*@D~j8^|O3x^o#8lc}ni=ux?)yt9?X$&9hmiwc#hG@6{l"
    "N-I&4=}Ad(K-bNdm+3xvtd^ZYsLt}P7?rVL0)Jp-y8f}K#Pl9&ZBp(LdwxMC>g#cp1ayMol!-~DIKCeLOmDA2yY&1VCa3w1CW{MZ{95~&zvSd$"
    "lAZC?b@T^4QBXwDzs!K?PlJ{KjZ)FahYNEHReq4iQ5ipV@grk!G-@B2nR7U^vjhtY_WoHsBY%d=f6in8qQvn(O9_-%&i`p2kW=RVpXF4kYlRs6"
    "oX=x>g;e}3B~UUa9Y5!?09D~qlA)ZTX;cv!O{j7XL8{{OvzpG!)l9j{%QK<+nLU-qZzSvIOh!)6O8<W@$joPLX3p{%%jNH9{%CWx6#mQ~i7AuC"
    "pZTMK&Ffn}F;e-{J{TA)nLmqX<QoAcS@lz0XKB$id3>zrqt#ORvy`wsot4g?i*g~U7lX7W^{i58^<?6K8S_&6b3V^_0;g%5IwEnn{7jQLaq{Kn"
    ")`?HkLc*u{ax<OAy`EMX{Bt5o&nKDIfSq-gOq2d8xT8>hw-@)cuFC2NoPYoNmhfPg1)0~Al2dR#xrlqyL~AGhEzYw4fL{8s>U4jUUWCHT?0!Yw"
    "SKdcyI^O$n())U%kGtJEdi)b7o;qTpm)|svCs>{zC)4ywBs!53Bc1u8@P$+RA-;+);-{s`C{EIvYTl;Bs{zyNnfysT)Ai@4j>-!Up|%}WDpO9S"
    "OgY9gzO&KGk@#*NCf(%r+Z_$-i9P=s#~$2lqe^dYcjLUA2ZXZhqf)jive~0N-zoChn>^n=0jZdqJkmQUni5jnaRYGvMl>(6U9<LyO>v+3B0NVx"
    "@qH1RqY9eI-=J}nkY!pg!sw_9N(1;ec$HJet5b7$l{1Go&#K#tSuT?J!V!a%tap^ggS2G%jh#xmKNkHwhx|BBX83WGi|6e7wRr4sA9r+;S%<~T"
    "y14J;EB#GsFGV>5*F_oZ_4pgq^pu(7WR|mueXca)@8aT(!dWOT=!nfX4ep(I<P?Lr&Id6mEbvL1<{IQjQnKEz3!A27z@K96DeRf?=hItQ^PAet"
    "&tn(skJEI*@WHe|{qY)}sfIh!*vu{5PJHc%P5o)}J15>WUmZV1b#b02&#v#Fkj0hCGRze2R@0cmqdbRG2;aX*q4dg$CyqFE;)_HKocP`mM@~F+"
    "1pJ)$DLjeq=A-7~%%L0bQMLCr8N!QQ&kvg4W&6$k#_Kn`Yk#!xy!U$JqfQ9IVOF-^ti68op}+oVGj{wS%U$33c+@{c{>Jv&{{EZY*prbzSGe_I"
    "ZU58mo46B%l7;Js8?npx%lW=Xm498`ljhR!4IM$+d0la%j1Sh=E|%HjkhxORRL4BVI=529TekaP%X7ZNPfZ}H0&sOsrrp)&9de>%ylw;exh<ca"
    "HYnDl@&Sa>@?+Ym1Y)kvvlv)^dTqy2E-UfiOsL_RC_~{_nV<vAgS0UI^N?9JUymq#n9hV4)J)o$4L7LSj2vQoeKCPV4wIXbUtG!TCq>kUT4kEv"
    "%))0|R~FZwOs~rbN+zhx;{q@hptpvY>8m8qKZhW5W-$4q>jDRi{t2xwuH#ou7BaBYb)}D;SPyO1*&p<eZZ`9-jIO8simQpP-lT)F{@A;lTnsio"
    "Y-BJ8qqEO+0^*~hnT@;KTP%!6pi4QsvQIgm?0eX}=L9Q!^P5R}cXmBYMmqn@sk(4_N#c~>CZ(7Om|pK@AqkB8lr?)gf|iBYOv_~rBe%`W!hj`t"
    "mB!~zUW@eP&S{#`Iekto$6N7ogbJaCpy+pZ_I5sILI#jN+ruD1d)KL#-9oF+O(+zNmU(7cPz54<2aC#jfWtI71Gb|7b6U(cJ?xi|{3s`q@c^15"
    "xqYkz6S5oi%jvz6$6bC^uA4v2xXZrK=Lo+Suf@w{lSO6R3Z$v$iSMQDfmxaJi?YeDDo&oQX<q4;JbJyYqez?gm>I_puS!(TOaXAfd}eli3`gnZ"
    "=0UzGCu5P5`69hvr!1Cw8;+$`)uhn78Y(53Il*l_l#aP7e5Ja$;0maY7NNR+rXbr(B+JRd$l$x<c$(IFIn9gV+PCM=6&G*PY{OM1$zK63DlKi*"
    "S;&3%)!;A67IS9ar9K{2>Aj9^tdf0`mghawwWv!SBxiC*Gr2Px@X8^;Y`a}qZ|ZGgnga(;v2el+yv)K?C^~ZT*ma4y50CyREAQ)X$qg3kX;NC3"
    "m^Cm8JIh?~21hP_<x|Q&Oq0taqaCyCQdXv4lCz8Jt<plbc883c;l(H|=iYv!vs~%<V03XqkPX-;-_oM{%s(o}Co}5-tMYAny~lxUU%+W5C#pdB"
    "84G4`n(QA*_A*$If$8HjrJf8gZb~WIG{zPi&%6&TO5{R#RnE=LJ-w*2Aa~@y@G#Y?RYTTc>VC;Q_;lR+V%+zBvZ#vw=GIId?p*w3C9~Sh)ic>y"
    ")vqR6kj5XCSkuvxeHE`cC3}Bc&A4PAa&HFa&06KvPLdoI?@SK!+$v0I`-ohiyY&Hr+#-tiRc%|%#U9GJGm!^Vv?%USl&DN5wT3bI6)mE*%YuBp"
    "qr(>DyFQHDyXV9o95K=nmkSk-@`%fQ!h~LRCf#G6>wj~2)W6}IoOSNE6UgH@m~wP#Yi(!0zkl$t|7QQ-)7EzXXl?Is_svn<a=bvQ9Aa&MZTF9("
    "oumGn4<8Ob#B#pi;9ac2clLKa_Mfe@pfs!a2OOmS!3S6;=xNqbldhCzMeJ#R^TV6>u@|N;b3g1I^^bS<UmqOzKkn?k>F<Bqd-GxKBidGrieF>M"
    "dpr9Yz>#INAb@t;40Jr(VB=S9E&sZuW_h=O%$>f#Yln{b8n@v*eu;mDU;K=J-GaE|A@jC$L%-ukk>~onh_)SiLEr_dqf{t^4lkp1R3P1;qe4%G"
    "zUZ_=<x3U#u9Uv-hWd(I<+yI-yDA8MC0a_gT~BqS>-!4cs|UQ16RDuniTo&SDUTmkL}iqy$aOlt=MxKX`VN}%RG=bYaoSFZo`sRGJl}~tp}V30"
    "6MCrSiKy*`PUNDWu8KO5?yKy063~D`Ut4}V>^OcW#CSNy2q>f<c}|2nJ~y;GZL}Wv00=u6wMzh32A&g22S^n+!vqo9>jZwp@elyRm5%Q^_}dX}"
    "<?<jJx)^lOEtWeWi0B3(3W5^>68oTB;0GQMyQHz#2|aWp1PNqE>3&BFV%G^}h-?wGT@0y%e|``s&(JvZ!j6pGPNZoZwtcVTW0)PU!@g%X4J)>T"
    "Aw{H4Cy3mDSe0XOxLy>=NP5U8j!=0~7=-_qy|?dbD@XQ5|DR7m&YEF)<834DcVjkLq~mlT2}!`=G|l38oL~p{fC1Yi&>g<}tzSvnTl>X?OwYM9"
    "&%IB-;4P_CDwRs5l2nqU9}5|VV6X>P`&2t>P@*FV14;>~+^ExG9A4Ooe3BVSBol{&w%-Yet`3#c2}5vLMqZFaK_~J$F*qzc5s`(b3Ph|4^#YN^"
    "9f6CH5kVCZflsm2(u#!<w?>o@J<MXFlNizo6XKAPxFn7vpE%@49(YVdhOtLvBzO+NZFy}!PC5xH9Q%Sxp-T8v4i!tx1z|)IffLUt!edb<%3~@*"
    "hCazRkPt89m_*qlk?}$$fj*iuA^H=-;Spm<Hew<@Ch=)OuBlWiigJVzJQu0!1XPSqeJB#B9hD)eZK#eNPr8z2lKu^-ZXv2m{P9Toh||O`;3Q!Q"
    "{UA(8kU9xulz2gH;!(p;eTYBAi9|*uPzkjT_a&dINwVb0L^WF|s3*p#3o(;9OuY645s`4%^NFesVWqk%Q6Z^_yqKEW?|{M7Je`PI(C048^^%lK"
    "@<!5wR%*39kJ^lQPR&LN0Tqi;gN{cv=`eqZz}WYEYLPfbF<waGN*$Csp+Lob4;@;_*drxG=_E=qv9CiNE>My~LPr!5djmgEMfyoXy&|RxbIqwi"
    "0vT`*^@!O%@+Rn7iKnE1_!3ZO6@I6~4d!{cI@>2TLzJS4QKlpgdc<VNb3nb+^GVgktRe}INT}@+)?`pQgfWD+B(=zmCs?0Q?~VecPrQJr>yVJ>"
    "zD|HXT9Wh|vzAEqd_m1e{KK8!ZAzrpi>cR<&g?LwNV+|$7(U!KNFn7z^-QQBFiH|x#2M&0bYw}&i697T0^z505;YRTC=NY=S|{j>ogjd4DkV;W"
    "5KteD1odaCHi-iXV~059`5tptkXE7g?C1=Vx+{cIk`T&{=4=PN@&eUZr0>wPNjD4T6jdScJY?`$ktU>Mh+JwH$*oTj)XpS9L>qUd0HQ+Of+QqR"
    "VjZC!sIf@Jf%Qa=$0CWALpt>^`aeXs24{nS<b{MRA|?PJBKZ<Dx_Ib}Xbh?gbzGnixa*OO(^!#^J|qPmv2>8GCKX3x2Be`yYK8F8AL?6NNooV)"
    "h>#c!Rr6DSpk5Wm#2`oyG1eoI>QKi+e(H44B}694vf?AvSVE_gyd^H=k<?g7T8c(Dg@N=ax*1})>yq@4NQHtr8Z|BS33cy?ie?J<mU#?>0S!S+"
    "VuDUW8iG_t%<Vv$kHjD*jlvR%K21X&wJUTwx}oQBm!vMhLn3KBR^BuMvBY9ng4!p}MG$K0>eNiaCuUNIWIkbBML+A1E`-*@a6x*Pgn{_NI*WvX"
    "SQV2<a5s#o2azOEqjy;6Q#DXa3{^3Y38dNSA8IJ-8{iv_CuErf;Ff^E63YS-7y2Ps>iK+GK6<@mHuyf(i$u?dz;e?PSE;=vjes6AIwB>4VVgjd"
    "iX?QBVo7XS`Y>#h&ZV({ut0tZfEZ8XtCDAGL>gU5dZ_nvhoB@<zd=Z<9r#H{&~QZ~oF6LrrVc}@G7PAeo@BmK8<9q*u@klxfl&7$iT6lWNW(zh"
    "La2TW;lzbF;fw#Nb&0byW_v8-q$8j@h(;ooIZJXutwbFu2x4#+Iv}P7^FvmVG!{{(3<1H_qE3f?Pi-GT8lV|H)QrXlSWsjrK!cL<3{^F#Gm+XN"
    "D+GEmVP!>{gobwklSz$<JWJ@1A|%5|nFwSeQEL$0zOpI^n0g*Xg#d^;qzNJn@g24)C?j)?8oZ-f3tN!76w5Gpi}EG?6AHy!ViT-7lDC*G1RB#x"
    "eiPCZ#MF?<BvvOhx`Yvrc>%_D;u<;@kD>wk1@&_uXtm)IV<?WGP8As>qNHq~bYk?Jz>6Rx)P)1d8Y#d4OM0FnVFy!h^`M5yJnoP=K;43@!o<g*"
    "K}`(BO=CR<M`}arv*0#WQu@Rd8jsWfM-U0ddg`;>-Z2K64xW$*xaUa>eq`ZL#e6k5kd#po9a2M5Q-!WZhPF}%Bo#5tbc|}sJV~MmLMsyv(%37="
    "uu3Fb22?o=OklPjoSeA7VHSZtB>5pKlGOwXp+j}>p(lw9WiND~{z-MiZlS6m410kz1l14W0uD48je?{RNXaBIbB}P4wME*FB#`pza>yX3{zp2T"
    "dszp@S`xr=_CvRXf{_yS32Yb|&C#laB1|x>K+XD{M8{AuQHZ*e=}cjgN7&931$ivuP*|yFVqQWr<!KyBTwr3yCI-_2YH^|}23F~@nM*SarnP`W"
    "VTFO^!B`+^XB?zbCCm|OA<b6mQa+E(WW`e7fnE;LzllR=z#<ODioq^KKc?Z3O;j2eAf;fg@O2E73`stXLuB=|JLnl?To4}8)NTof!V2pwfOQk9"
    "F@eT6SOk=l6rtiYje9UuNOKE}U1XF{AE#bQS~rny2?t{(Jr~hDDukBTSV;v_cIx1ot*~iHYr_f<U;x`*)TU$#!k{anV5HQDRAh)D6Z1ydCOu75"
    "lD+Cf^KlFW*Qdb>13Oh16Em{LNr6e&rX?IF*1Ie38yD_dcP`vl?n1a9)Is3xLbO^>a1LiKj$h$WZ%c~i#qrywI9dB}EKXX8Z%G8?2@=$|rxQE`"
    "e3ii8fllxd2vq`qM>-)uAXW+do#=!RfsRVxZ)r-8IHZeL0aJd=Ax(e^7zz>&X%bYx(9q$KCPD=a6_V>MH61GC30#KzivE9_J2F0h3_Jf6BdcY8"
    "Mw$5u?m5nM&BbQ6(nNt~)46D$Po`J15#EKF3nHR@jtyHYczLtPL$ea_tOz`_fQ32jBEG%V=UlLOwLws$YrRQbIHf`sw6If)hxxr?R<Cd%CMYKQ"
    "g+$CE?9`xe#wIFe4GW2-LJOyANUeCGof_MzrJ5$C^ETS4b=d-<Ie&AZH}?Nqxdn=EjkjyRG=Ik<LBG3bD)xIpGw6@S<zlY3-@gpocyauqy^SZw"
    "Yu6&x?&;2SvcT5CwmC7AdD61{XiAhcJxOa3JzZ9hjfRo0G?P2mNKqk*rLG86iGe5<L5dMy^egKZ?Pp8t>{v(5#-eeNRq$f%LLcD*AATPl=nV^-"
    "8+i|Q_w{Wv?u~ouj@)zi)_sZ7pC534pGH|O+jNMRcxE?c9QvHstMo0QP3NL`%&S&r>cj<|{6pTgpEf4a@<e00t&Z;IEc@WN1yHV?)y)f_&c>th"
    "W?zrTpJ#Ep=Ub!||F})hw~9TWl}Y&1WeFSS?n|2!m#Lw!`O>{fZE{aDg+@suTf4cpTN#Sh%hlD!ZEA(Vh)ZfLM);P{ECeHX<+$$~H}0jID^c^="
    "%;+OQxe>>?YB)ir5eZSQOwH$mnVvTuEG1Li`m2EJw<@X!%Ffif{(1=2Wm+ljCLcr;$BW6MeAvi#+pf~vza`x(Jvu5q*G#Fq-W*>xn^cU_cpNo4"
    "K1CGgrF`p4^NACusXt}@>E)k({u$(-Vg4EApE2s%Op`Jtx)6NI{L{-n{roe?Kg0Yp%0E%aDHQ^}a^6Zw!!+qn#=1fvO^Y2u->#gNHpbSZSTlD7"
    "NYQ9$9;sS5>lwPWcGx8I&W}lrrq4E0Tx2J{J?rjlQ90Xs^OO3;jupf^Dik{2IcYY{;FJwb1ub9;XH{UuQte?&VpTdH%4hWyt3VU^V2O1(XSF%4"
    ";TJD=Wx<jXa~@FSI%&BsxAoVDg7URUX?>_xqmXO%s9ekSd+Wmwj2sMHH+D2Xv<ky}9Z@x<l(N;<1@EYpt(|<}-&UrLGK<|;`mzIKA-`3Y@vA0T"
    "<a2dl?yK^sUfo4zcl$+lU*D(E<h=0;w|M>PI0ij1w^}Re`mzR@|EdIM6YmIQN6EjEk-uK*x5_m6d9>(H7TOskH%xLP|82U>7GK^e9oJMVk29A4"
    "GZfxL55|Y9f2|Al{ta`6%<#=E*|I8mtB#^v4oSJWXY3g851F3XCn0Z!Cd}UNGQAw;t$&;Qz8lKYf5^sE=DYA~#*slAuf}acQ*MD*x6qq5BFD;@"
    "``mJce;kSJbNpS(X9db<|19M*oATK|N%_p8yf~rBoCW8W)9|_F&Ofuh$N9w3I9APa2bk^jW=L~QD!wq_X>v}VX<D9r4~&JY=cTvSNrPu_HvPjm"
    "M$OZ&3^X35&ph{(Ph?yS(^LCIM&C1GNZ?0K9nR;Y*}}c^((%y!q)+^Qg@3-g<E3-!^weuEPn}Bo+Re|;!x#0}TCb=~8~oz_j#D+isqF95U&^-t"
    "K2I-(jjy@a@MnbCyLc?pKD+pCqu04_)Az=88cGCiO?O^n+bPo1o_%4zSUwB!4Cl9qgt-8cxnOSP_jTgB&dvA6&A$5z7m!?}MReCUS6>!ws@Bzr"
    ">oOMZHch%<Tj$>F>8D})&AXomZ=Mg{91LFXn*&T4mW%n|)8+IFvAdC1;+5mpl{Fik-h3J{NMnp6Nyo2FsLTr|zd9Rwy}J-Zd*KCwMRpk`P3Fk<"
    "eTy?=uTG8^G-_O0Co-RaUh58Pnk5Q%pV*7*xZw9aP~KZK0&gr!Qz!Z{M!zq)irW|N?60+Dxt4rLBKL}Kymv2aLHMvMQr*u^g`tX7pN8k32Dca7"
    "#=q&B68!TrKC84}knVnlbuboycPfQvk~}6l=4XS;>4?a{Q14LBX<U|0+HR&hUhR35CD6K9{rE<$-1erYRN}UyMwUG<eQkCABT+iLcMGTYuh{^B"
    ")1JRtr_a-0v@ayUeph3az_I>I(O$@x&(dS*;$N_iVmuY&QH;;=K7H#nA89_P$#Pm~@<ndQIRpAPrtg@(BfEqMkTJo8oZ>N-kl}&R!Wn0@2v>Go"
    "8Q}vEF+R8$lq2akb`yMgh>?jaLwtAy7`c=&V2UDw2yOg{s!ss=5@ZgUCJ!ZbxELlf;13WGGh!d5bFm?nO64FE<yJMw>e*5C3>5(~WMTp?BcgAF"
    "68<+tBGV}pDoKeQ2A0SgFqa~OR|<<Q9<hV!B)IA^Gly$J_3@af80b1Efx<o!$*hc+Bw__|p9+Y8hqA=3$H_i1g}!5?gAu;OS3rLwpz$>G1I-KY"
    "JmQ8&Q9zS0Gcra?X*dm%1C&WcfWVM3alFqp04||eAeknro3D%XxK)Y1umj>un}GpLW601lV!87YPz$7{;S#2prKH2i1NsdV!@*<xYe|RXuE4yC"
    "m?OkLVg{p)UDaY>TZ9PE6)R>FTCiH69x)d!SZq|IFcBfs#q0-li4wSw8z<)KDw=&}BC4tcJ5)G9vx;O6L@eEgYF|l5Xy~BQBw9G8zr-y9PxvpP"
    "p*CW<_I20kaM2MG6hqNe9{-i#GRO^d7l7bJXo#TW#w5!jXeRop-t?EK1IM^0Q7&pdpJ0e8qJ!XlH{!D62r-m|mXh4Q0SbaNQG-)2AfBSpsii1$"
    "fSh57mI$a4Oau`}%}(Wo!tF%B7}E#!f&gSu5|u}k#Q_KnxRpq>1L}<lBC&hhA?yNh5ecskMiH)%o0_VKj?2A-DD4n1F+Bt|lqHEkkg7eH%yptl"
    "(_c?<A^^E4iE_pGh`24NCRAwx@K{_?6RwrdjY35eKtc+O>qBf%@aPO3$U!dfF^Wq(#xGDYs&L3%9bAuCT0M;)EtY^gV6EiV3mGP0KE|p)#N0VO"
    "2&%6dm(>eN46!`m56Ex=MzY9;TFN5k5OEHC4nZA6+slL&Qc5U1#hVVwr+S1+4JZY~$|T~kgCz%9l^P0>$?NEDCOI`x%GQ-y@I$3<RX+<^gAw=O"
    "G9(45SrFs%rvzal28ShaC-Rjl2N5w^hbV)na({`r#v~OHH&DoQXBvfY2day8G<(1W!41tV60+tX!l8{q2nKvWS%^DI{5$;Nv2cgTOTgf<$ATo#"
    "PtgxT?l&I36BbnBGKojPG?N5EoI=Ee+`CCWNw_0!w3tgIag7+E51qjZC=$BGNTxw?2(loiTzPagiTbl9>o7+<=qpJAN~4IG*HM5Gs70S<okQrU"
    "xPVnA(T48MFeoQxvSZdi+)TtzYTH=JP|QRnC<(<xh>?Po7y1CpBw8^vB%zgJ?u#B*ov|uDVYp(sj-c<8NHdf;6{~jQj*12jk>s%klRTjFe+e|D"
    "&&iPLh&dX9G!PMJ)uzUg7>t10R9Yk83VXUA=q|%%K*HlGBvDmV$tmQ5+Z?JeFe1(!2gX*+ngRV%upsd$p@w2*6QMIi*2ooEV*pVVGd)tWVw5qo"
    "I0it%gnC2kl6?8-EU_62&__dXP7w&T7=j<@J09Ns5U>?uWm)LqAYox87{THO_X?B+&B6ma)E#p3fU5Nd%W@Pb72kpMNnpSb0=Ds}1fCLM5o;@`"
    "qX?8lAuDeQVqzGF7?}V<B8YAQ&4y}`VE8NnBzHdR^$<LRmVkO8(t(Ku0M&qupp#H5QlAI{)(cXy{Dm;NsA3742!l3#qkD&FH7XWu0~RKr5kku?"
    "*hwIhBp(T~z}SPTg&BbX7FvU{bkK!~Qqmbo0^x_K5T1kw0vUqOFxo&aOej(SP*wsgL^kLU^jruu3@{0O!o!oqpvQwNF(rVg6Y~X_gARou6&4gJ"
    "7noq7vNJHuP-j5rL$`n}h<ZYg!AO9{Lf1i8@<1@rnV>hpobq5(Kt#DK!DxUP3B`vVg#SqkP!q-;1REMQ;`9K`O40#|1TWG0;3oz#NC18@YC!>^"
    "VNg>Hmryh?vpm?GF-V2w&%%Z_M2CmPL1`Ywb~K$2ddWl}Wt7Ai07K}95K|GT(x{{51Jwhe6c0lJMyUWKItn37SZPs85`&1qRaUrgGb`2@-+q>$"
    "=0?7rYX#g-xdRbrsO=>rH}aHRz%r-uBlM6ECKLU7(9O_^B&bQEtyy#=&_{R#Yh`c^eNB?=!L{6HMFc|#!)b>#VXRGhC<hD)3AdWZ<~<ca(jn1x"
    "pfS;k)Ro|aL`{-#x21j<L;M345y{FBJf|@FevE=qC~R41VWp}tCVS}e5>_5-21tpg8w`CbVJU>)6<pYG<|Kq!Od>%#j7J>^XQW1Pws8ZN8reaU"
    "5w#eR(F>_>c!^|oqJTgf08pCTFt9vArH-g_&<1`0vlSyA30?;_HVkGq<O5%;8*bT-5;6hnIbuP9SEf&G;sY&?F_3(Pu$mKPa-tKkT7~)!l?sJ2"
    "P9RG}4Y9;$n~}07kO3MRU<-2^VGdaj$_`ovt$>jVm|>}7@W6xva~@2Lh+_y-JNq$@Wf2+}N-Ob|u7nb0BOk27utF^Cz-lJ}Mg0lRk9}5R7+ugF"
    "0SHASCah|Go|!?SVB0{dB5t5iA}jP?!fKbqH-IRBGqCaL7wQhZyn|s8&DvpA7$Ob55nUD~z@{RB2UB1b5q^?MF9B~cCxRv<>qUmFG<|RaOpH)A"
    "Oyrm+$WU7eYKA!i3X9bU!REckI-d1zgno}23-0SaDNCX4_`<|rvWXn&wGFE;`+DJo_@zc@PaF5XXL>0VgvWC|wjOjoU+VxhUk%t`N2iN;ScE?1"
    "!Pv{JUNgv_qd2T=gj$>Eh?o}{VqRoObRm@F@q&h0m9dh-ELXz$60TsPRwEMqp%-q>&1#97-kWJ~%u{~Oq}OdSoE?Qn<<Wtd<E7B^d|i~Wx=LX$"
    "4=E0Kdg+F1R49U%afJR)t*&H+Smhb4CA@YrCIos7C#!O7iZM0j#hNJRmF9rWxK37jp?tH9V{s{?TQ5aeOwiRy3Ivxq<(b$jzpM&ok-iy{{2FjG"
    "5v$4Jo8=tM{ftnHH-_sSWthg5x@e(NL2p?D)mA1ax>F^*Q&)AfltTmu1<ne)HS-3FY?7^ZEo8G>S5(_r<cnCHa@$+7X30FqoAsM>WxB_9nX;}m"
    "0<$=nl*^Ds*g*dmS2|b5=mOSIt(H|m3$jpv?&v116S15G29;4ox~fQh3plD3#UkdQ2%k|>1<N26uv*IyOZi(y9-BqVDm`I^j7Tq()ML)zBMW(A"
    "mQ5<HSEf8R|0NG%E<vjQij7wwII<|ovQ!C(4P?i{-?8uqMYOR+NurmhVKBm&F$*}XY(u>+-l_DHB2&Vwk30<N>(%y$AWaj-<*qI3F-m_aU>$6y"
    "w&+?J3NpR(eZ+wVe+aS;{deF?!vBc+72qF3hHpvf!(>$Zcu8qh6+%hdc#lA9!~0AAt3n3L;e#dJHZ%(~gD_L`orh#sBdb^ibv+`3t=IE@okA=O"
    "n{v4ng!#_bvd&XeU9SS~7ileNAir3*huLq#*HRJ|)m3cZzYClxEq@6^O2FCQpvdSF%~4SwN6W=Fs{E%SgXIH)t&+2mC+lRv@}Viy+_43wO0kQ!"
    "$Ape4D|k?mRsS<KPV_^<FMdGy#g7QT{2}4@eo*-34+_8cgTn9qpzwP?DE!_J3cvq@!tec{@cTa~{QeILzyE{6?|;YaDF0_1ECQa3R1N&v@v=0@"
    "tnUC`w!9cW$|~v9&R}X0cPhq<SUO&J%C^gcMo9_qdj?F$>QIj{c1kevdxnO11f<=vqS#@pkR>q?mgVw8@XP-59}QnGjm6RJVPIdiY~8<h3z{V@"
    "PpkKk7l;y9?G&qZA2ZoDt6#b^gzP>NWot^2UZpbYRA-Cy7%qQDqJcZQvrF3@SI6QaYwgjbm&dXsUnhAw$*U&$I?2zI>Wc|<hEQh+t4Wbgit?mL"
    "C&fA`t|lcqDXAuPbW$fzN=$8qsjjF=%y=Pd5)C(`#SUqTl!hU)jw6`~Ta(c+M%t;a%=RUX0bn(pzdR9BvZaZvt(T@o*z;VPitYFZGP68;59G%T"
    "5G(QDCk~rDM)7B<yf3^oH6y(?HRg?zrOA2CYLlra$_I+(ZH?do^mfH-0fgyNM!<ZpCNb-9BwyUY&xf<mqs2#32e>Bz3*I;i?gk+)EOWyIcl)@M"
    "<nwM=h+Tr%6S$#>f8bmb@unbt0`rrEvV$$v!cRxW*hAA;aD@Z!>EntPH}nGD>ME3H7gSrGUn-AFh)N+{o~hB&g2JpI;PgxhK!%;nLa3%<k*S|X"
    "rb~EiL0(M>^usvALJ9Pf_yW!*>WA}5yN$k65Tj0hydeJZ4QkES`lhNYNS9DwUbP@tR=5T%F%_(lhUmd6Jy^54a#ewyLV@uEJp4{cb#*c&NnGp|"
    "X1@k`orr(8s8C^*4|CB}u24y@t~>ePFUxzlEG;RfC>_*|WOdm}zj{Pl73*WwtHjb$J*yh&JMC6qPO_Arr8-*@S<(>E_d8ihPJ&8dm0w)K6G>C5"
    "LGoCUuj8gdSmCPq#SMqp71v=?uu_2<d9m{4qDq~v+Kwd(N+p&UT~vQHS}@GIb>WAz$8|qR{STwo7B~F-J)eh8_D}XC`?&Hz!=Xftr-6yoqn$k#"
    "S*XHDp~^BdT%zGh7&$Uf<BL>~aVe5XO|l`cX5{0t%_Yz3*uwEKHrmu?x$;|wzaa05C+zAgdB%cOu7F*!TDXWtd<PaTTOI9U1m{dI%eSPgmaP7F"
    "!sJ?yTo{V^at{~xf4I2GL!suIL|ncp7uSZUNWQMa#f=_rqT&=zyb`4@@IPi(SmhflPxw6N_9(p+?*7O<u+9&j;^EuLxN$HvM?&{U-GgB&^;36~"
    "q5CV2g#D8K+CKa^!yVi1@AUmb9ZeMU`C&1^i%h>-2gcs(5RQvIr*C~&?6W#0HWoNDwv9t#7wz{0JPipaIQ{LVa0j|*zuw;exyQ$1QaK7KV&@l}"
    "lR4aeo#M{Gyb2fkGTygo4{ycH^(EY|^sU<}*wydpET{%Ig{v?Q+}G}*^9N-+pggaU;m|r>`=N1=U90iDAvV*4rXh57^<YzfJMPQlJmExNM)L0M"
    "e|y3zsf4JI|LXYQ<er(npHk-%K@j2AsZjXRAGKibrxpv`oAk2j@f8G|pKl&eg?DY%F~W1)AgvfMoeeI>1H7rm2f9e;jw7Bw<90?pDW|VUf6*tW"
    "$M93(bQ~Da0Q?CEwX`DOT5_y*=k#}Iz5x~Ue4OLWa)Dq>YIRiT!uS}40z!GJFb=4~)R7m19`PDW!k;Hf)^E`P>i#unk32p(WX=n9&6}9i71LYu"
    "_Q*5pNIQH)lNS%ZHdLolCo$Na*5}g>VF1rEqbefyKZU0gJkmU9)CA5_5&JL(>^ck&<B0V}kRP~F%ERMR4uNtN<wGs-iSroP`nM8RlcYz|h(%;9"
    "OnU682e(zYII#y>Cr~uPS-(mnySE3%KV1rqC=vg98vkiN*3lUJGki2S*~Pp-s0ZXRAN-I~`!O;zBTXp0xZxj}R0w3ZZ*|NCXd?LN!bhF?_%ET)"
    "gTr|w_*6%taAWL(12DYw-~|pxIrh{G>gmJrjfBwziibiuP5!I+ryAN*j<P_^#KBul`Re(67yyS+#Bv6*%YK~b7Eb=ZDuw?i(5U<qHL_gt5~ab6"
    ")x_t51QP}?`GC)F;eYfJG&G3JB{DOqBJ>nW?CA42z=z%j569?{QmKZ8m+5bf)8+_IL0#d~ai7u84eo`(PuDy?5%}p&ZUTG}FcOrJahNUy9$pz="
    "&Mt1whmF_nL3Y>0VJkg%4+}?_57(t=9%QeKJMLkAr`<;w1m;lo>-3;>wjG(;z*n1~pLN`;Po2B(mS>~J>Qz$R2}NDrEC#t<>dtXt#^z`9uts-o"
    "4v5dvUh%!C_WAMr#GTefH_7^ZO{wYcZEd@J=w(OI$LXv)-kf&F2J=xmUYo2-Ne#Z6GT)CJl|6fA5+QfjxxddY_RwUi=R6*wQZcQbRFejJ5C0s!"
    "hXr~Mm(i<VCV7b9c|EOjMdscQk_mO6Q@K~5a!*r<-?b$Lw(7{MZ3gLmuNkDbycv*&`n~&8^?O&S-#cBucT4Ig{krN&GUYKjYELhz_gME&*7OXP"
    "QaNgQ)|E3=$vj*RWy{0f!^kv$-(^tuJ?`G>U7X^zSj>->boBdj#rGx)laqQqL>lOIcI(6*E)aTM`)Fk<6o2YdrF&TOG%{46`|KE(<&Y|q-M!75"
    "?jBX_+40^<u1EJ=+4f8SsOv2Dh$ob%B{|m)a_u!`E6dpq*BZdpq(8XB%x%Y^%E_?p&{Y^tIsa9mRL^bfwLB@DHC)(i@+tU~1`*EkvNlU=<gB$l"
    "$}tyh{i-8#q4C=3GMC@EJ$K^HHO7PX==N$bonOuG7B|z;)|R&#`R?9U>eCdHFs4!9kV3b|mA&<VMi$4d$(+<=?mafM3~F*u9-G?}HM!^MWUW3w"
    "IGOjMy-Z<%!O_!M`fh_hq)%Txe0hStCL6PK?!HzJrDbpQq7`QMdHdv@sfabqunL1!$_m!(abJa&{!ueRzQ?7saNzE_)R?M>Nwx3bjj$Q1x%aq<"
    "X6zpE#WQ2km^-AYUYR!-pG_8XLbvB05vuMyJyKWA0B1j)H+NZ1`dizzZ_^T|`)PfW<KmI5F)qQ{oD^?+X*S2Ci^i6Q+^)Tb#GS7fbCT7EY~mYo"
    "uf0BgcS67Gu@EgpaN^e9n!k>BxEYcID%YkkkwQf@k!P#EWCN-Q9NspBTMx(uJ5<+ZiVV<Dv#niz3VmtS8T0NMe%5E*2SI^dVRm<0sszA4$XO!g"
    "Fe7D2+px%7>kG;rEPZWB^SVe}PiOA6D$ZQE*S|M!`DS+kRixJW<9XwN6mRq3Se|SylOGnrcPVM#HPWT6*Uox7?7rh>e1|rCx77~$yB#Xn9tp;~"
    "HK^STxzp_}Y2g-ND0?q`Af1#Km)Apiz_*o34~62p)!U-LQ!Z@tkRx#kTu(u^=wm}iaTp8k_y7h6S}`Ni?QQMp>?E-GS??)Ogd~M<vnUs{gjkg>"
    "zmxtwhTog#!q4=hdF5qFzS1Y{h_)}1*vA>UcWDQ2kOeefCgs~pZ$$gW_CbH}`t8qB41S>*3bZZhrnLjM=(UjaTIr!X*<$N~YCcb8vz&86IoJ1y"
    "QS(g&LU?*>q$qnNZ_T~dJJ;6hZMl}wpIxm~BX>%qMC}|z=}Y<_h9Ma=)WZ(jw=>e42Y3iGO@C>B`8XR~EM{j<<%S>~+AH24#hs~90si)_6oosX"
    "c2fzyi0)+b5RW(y&PmI3CuYFtyVveSxM#vW74EI*7BJMHB$BSvtl=6{{fMDErCHE~6r(cEoQ><$B(3SBQ$e--IyqgOAv6)`_4+9aPWP$Y^i<HW"
    "?DmPy(@Q37pA@0!?u&E`TNZ!Zely)i4*YCR#M6DTL8Oz3NRUOaZ3VW?VA}@l{wtp4Y_wXpVoNwsTm7x;)zujxn4~F2({~3)gLD1p9TB+JE04gF"
    "lkS<={0c!K%D)N+hV#*r6cN|y8Hvslo(Eq}&+inTzX~!eM~Vk1@~<dcm(Zm``fIP%qn4Duw!8jU;c9eW1uXbV`Hp+7%D?8~?*aXE@AzG_d6Hgl"
    "n2$Qj`C6-wG7aMpgd7%bJNs;1cIISvs1a<`UGU|+tE+F@z4wjr@#4hA)t7{5(S@~pJD6The;>^*2cIrS<8k^?X2$%0S{$qJbLt~T{vdq=aJ-rN"
    "iVq|O2h>s25b+54>xp^+oF5M?0VF6(0y(WHfd{xC?m%q%^e5{L)G1AWFhbcSQSAvMtN$;HXHO{k9OUvj&*ZZwvS!YWxxq3CeG2)ce%TY2jIOS#"
    "Z_Zy7Sg`E)Ks+e424<<?+I0P(<l0&95Aecje{^wmIUAnC>OOwg^2r3l4^4SY41G3Jo!Bxl4x!|CRmmFHQ97fSXY{g+SOPF{c~-}m9W!g!Y>4@!"
    "euwqoJ|7dNmy`L3y2EVr;K=a0trnzc+Buqj0-t+Z2klRnH`9gWKG;3f_hPGiZ^>pppmE~3M*}&@#JgrXUxV>ojl3u0YP6yeew=(Be8G$MbF)<O"
    "Tf<ZHyqTJm&e#N~mc|3$@FQ96ssyJsJD$*Qsr<))-7AvnYgI+?Od(j?`(8<PfTpR4ziH2XXOGt0GBuMMMN1F2Ueo_`p3Si3OM@~7U@{+ERu05$"
    "vwVUvOew9s_T`t+Y;bV!9GQ6q<G|>;Y=ww=<3aoL`Q=A41U?TZ(^lj9ctV=zq)D~8nvGx_phw)2lGqT==4M{ffIphjX;IwGN2Rxc<M@E|8Lnle"
    "JSS@jG@O7Oy?esj!K<t9+PDlB3n&<zDEVERS)disfmVkUIy~;7|DB5U*T-ZXu(s5|WORHckS<z~t3s;r18Eo5Q8Nn(58+KKd{7-99IZZ~J8P0#"
    "{ibyHN!`$Vbsy@N=B$E8u5ERn>9Emvx<p%DZ=?3y#!U2<#$lQ*3ak(tPBd~>kaEx2Ks9!FWT>fs!BlKyQ#2Y1*q|hv(ME6c3Rv&$hM;t-?TeD&"
    "xJOOOKqVHnY(6Lab}H7SXtqO_jJaIenxshAzLFhDqCW<T``tX#t_vD;SI~J_x1>`-vAA65&TwQ9>b^li)hY<>x>MbK=A*?xJsrNh_tcrX=t{gM"
    "@VX?<Dam>}+>q3}@+4}u-x{y|1Decbx7}V>qb5ogexl~z1D*S$`OW#Fo8NVMK!m+^`;MDS2u%^RvCGctUEL@3MdF}=EEO2X?(3zN(dz2!_Qm9O"
    "bgCQ+xRz<ErVXBF?Cg1NUXu`2cMHh)xUG$+p@(EYy%nufMHVR`jOMraODLyJB9j!~8I8E+qdQ%P*)dM#NQQ1tJ@1ZZ)b~!XYB4!U$7|Cp{&qYc"
    "+bMlmour3O)(OX<u~YfB^UOwgI!&kRS=t5^qd~Vgo7vbh*_*B%W=5^67H!Yjb~PDaZ@=jgzw^w3xSlJ))zt}2fF&lx%QCc%)@~W)WHYne3I2Iw"
    "7Zu=1+>)%V^k@x0+(GTOPODb%Je^RZzP7E{eANxDY)svnhMq5J=y|cBVI7L@HVn~iHbiy9(+rWMV1~w@EopmLk<IQj@AFeMqtZ=Pi5Sc^3;eZ7"
    "b6ZpeqXwW4v-O((Wb%Pp9aAD{=u9q59Lq){6C4=tnQe)MF1uAobZW}0NRUCTrD$F!MHM_Pk62V3D1joElzCOM%1D%y%&9b(<~H#4T!T`BSX#V5"
    "6*d8|x|snMZ#Zt62o)?>sG6|^2Ysy}Cc;wf89=7NbEqteMv?-eGGHEOLuLa;4wyw%Fw)pm!bdUp_nGfqdg1PmcvOEga<?r<y?yPdx1Blay%}}4"
    "b4R^jh5KvzwS90$WBG;q3w>_mp^3TsJAE2oyc?SL7-ziSlr!G@bbI7JPd|>_&ncV%3olA3RlRL_(DBvT+Ouw%M_o^w{tC9|Zl}F_+g-0`-##zC"
    "_3oAT9$Yr{&i#_V?D|;vi=BT@|Mj!Kz8jSO2JGNw{=&Z?Ec}hxhs^x7-VU6LMlT<%&2D2m>;%#Jgh!%Y+QVG9r%m_i@fg<9(boK!l+(#mLF0H$"
    "T<!+&s#t(Vr^@O5&8sVesn~T(D^#R6ySu3>Vr@e9LiUNl{M#;>3t0@z;ctCd3t7}HqORRtntdx52-c(fh^0dMdGx6`F*RbWdCIMw0_=IxzMXWP"
    "e@=v%h3B>63O!sEO@E2l<wWLG-RGQNSZ%9HCu@w1E&<MB!b62{fhbNf2>j3klZ$l*_pioI>Zem<(as76Z8|OJ!dYQh{ms5f|0wm7jic0)dSf9y"
    "%6GUw%Csdht7!DUeJkVGd%OQejm)II3367PP0g}l7F!t<wB}UX+Ut>0cxpAPnOe<CBgV{3t;U#IIiyt@Gd;5zD+8myx;j;piZRWvK1%0WEr7gg"
    "Tob#=F8?byNo<4-i`8kN(y6y$#is~?W^nQ;)*{Ud14DM3R^hW{)2cytkk%x&c4<=ei+X8q;?@Ab8wv04Ez*Iz;AQYd$|l57Q$ljD*~ldlnf^>V"
    "ZgcU#(q|?bQ?{4XLI!Nf@m6X_S!_e<N6E=5;%VbSCc4YYMlW38#iH-=cqxW!AfVc#kAA<U+=ts*Jqk#@ki;8r(Ghid`|;wR72LH$&i$X3qI=7&"
    "o4dYQ_rZ=sw!l74dupP4q(8{k924GII;N)FJYs|G$kD5kG^@!xz-F6MhNFq=EH7)nZU}kbK3g2mPWb(WH9p4B<fy5NQfkOhbZscYimM_?^Wqv?"
    "_E<P1gO<2;M66g#Wt1~xA`}GW%t4xDeK-ib&rVJrU!T-esGshxf;h^#Me~k`e)_z1(s#L*V;;ntG#j?+dui&c>Z;a@xN`D@ACfTDQv4;e-D~#P"
    "^rwkK>d~Y<9UmXnku%f9O<ijMy{Tw%EKU&vZ59(RXKCs^?Nh8i@UoG8hf$HyShg)tG;XH-dIlY(W6hwkV$gUC@<IB+#oWZ5YKq4;gHCHH=H)aj"
    "rWNSE&Vt|^1VDwGnwJ=$bc|Qz?x`@9>6a^W&Ew+{#DKp@63+O`uAyGfnwhHRHM_-ZjB2{e;a!Z3RJvW+TeUJZQZG%Y)BF0MfBh8!mdSNq79Z1B"
    "&6A^3{nV&1uZT|dBeo`-3!r&?R6V<E(v8H7j;A<IW55Ch7OI~}{lw}gQ9m8^BZdBz`d61Aef_IZ$<P#eS}D@Jgi3?RbnA0|w8JULI!(Ou(;P0D"
    "0Mi!rV{V(V_8jm6vK8QQ^Q6IoFh0=_xzOO@umz#4Nd_l*Z6)2KO)tpcj|%WdfH%_-P4tmV;%nZVnO^d%Git;dFpat8Z|l^FUcPsyxswS-(@Axd"
    "ZF*$hZf;8bxLme0IJd?|j2+W039@I*#BccVP8_hrbGj3~Kafr>KSAzRl+6cFpiN9Rql!rQ$5%hWiL;6$a6#fnLF{ZvM?GD;o2pC!^p%2l^p}@?"
    "QQMB8R&j3qc$fRwdp@U5fqS))Hb(h|TGl^<`RIJ~36FoNKGvr`Rtta)YaP#wCmY+^#2~dewchsYt8$i^o6b1(*QzTpG=Caz*;u)c+Yt`&)DCye"
    "mda$QS&E4(kjzG(Nlb)ZZSA!`ejzJ!%nW3tDqU97iLGR1j+;kKZ}YcoI~oIYWv!5bs1mhFgy(2;YJ6|7QhI?^^GVxg^Rai5o;PMB_N0EXUVhD8"
    "QE$|gYZ1F;x_>i1Z7tb~Te6mv1Qnj<qXq96jPs5%cCq-KhmQ~zo8#}1E)?k`Nd?k@eDmmgnWf5%Sx_l+54((mkE8iwpdA`%Foji7TD~EPw1Ebv"
    "lP`FQjPwHVm7yIs>*^24j_J+3sZ_HzEKW8H;^<)Ss9R7SG|MdcMlID|`LHuL`fHq8>Un)zpX(##Wbag<{pM|cc5DD$IyT+VR^R}lS?7cVYY7@A"
    "!0lni1-pMRKO0_6rk_{6Y&})k358tEd1=;0ylzK+5PC97JTLG9zmwCw%jR<TdXrg%ow#c=%fxzswzsc&a@A{J%||z<muJKCF-1YUu+@-H$IjIB"
    "m#mN@Wl&&Q{;1n*(#&CsS$R6a->tO&l!F^0TkTphoKQP}3D%O)t!+TNN4ZGs78DUX$@Di<&+GQ7MziDoNn!ZR#svi@BL*{eUq!I`Y%$RkZ!6u^"
    "Lx2%O7+tCpP1GLQd1LOvL4vpbFl#D47Ko*T?ycBNy0@7}#lEO5lK?y}c3%|BrFj`MR~Jlkny&VCK;hRedssN#?W}Zn#^_GAwlNRT0eDzU^=IE5"
    ">o1!29qCVYK*&wimqpgQyE*gwMdn|p9?4Xu`<k*KR@JI10i)?j+P7+n`W;`>c+j*5I@P(#Z{bmO^Ngp4F_^L53RYxTx58c@xOS?U@}wRS8ymy<"
    "eDZnPAYE04!OrNsr1-~7XBKU=KSj2(q_S>4s!brhyIY$;1JSK8hF6VZE$A-oHNb3m?iTE?-y3mLhB)>#w!V+7@7??x%zpBK;jp^eGp}BzWRW<3"
    "*o<4M$1&GuS;{5JeaT(jj&h9Cv#rpXo<8ZGZ{Hxs%3SM{O#s`B%_So%O^@2Qzl8@tOLWbRb=c23rCH+Z_O}Yf^)pM6#HPU|YLl;@nSA}s<O3Zf"
    ">Bi*4G9*@9w9!YwdzM|xO6zCDl#IXYt%-61!s^8m^KWjOf7cXTHf&aTt8{ivPa-_m^(M+S&-SmWhtj9WHf~i%E2E+L*%Dji8lAA(r*xORSMG*C"
    "id`Ek*Q$#@fW4HkRfdG|p#^0Q-KS3BUzwLJaZ|p>{|5Z8dUcWSbv$wPQ;K}1Qvce21KdBilb=QRt<&e`{CR*4iZ22{k|WKp{TKTh-LYuTiDZcj"
    "BhnpL2R#mc5nbzGA!~!|;1KJA1vmy@sHqAF4yc9Z_two3`dMw7X^zd7>pZmqu<SbDEXJ^-*^|aJUud46JV|GE5X<6L5X;2u0mQ03O)L0*plHTZ"
    "z|L#s3XE!rMQEvBL)D8c+Oq-fNK#g_KcW0s<!Ux*wos}C&7cc0*2B8W4GKuJDaumZG&Z{Z3hw?=+^V6-WI?N7$7B<0!mF$O&1YB|HN)%<jtlHI"
    "zX<$ZcV~r7Ql(ysanLo^n*XQEi>ujaPDXKI)XA;OMZtBiWHHYmSd$YtO|i;R`zTz8-R!u;)L5Nk%RHFoOZp5ALz2w7)&z!{z_Pd+%g9LCg%!${"
    "Teq)P-KX~cMtYsLJa%B1R^4iVNN;|mX2&V>bg3b)fO$)Kj($rEv3j^X6RQ}D&cqXQ4(?ItiZNTH;ky;GuOYl#pPY15#CFA5IzD@b7?SgGE|;a="
    "IzHL7HiCE;B2Rh(hN^WWo};Gu1iTjaW2)Lpt@2Q3Q#G!vTBs7;qs@TVqh`7*&rgnzPIPP8btDZ=mIySAQf%{+2beR{s_;Re#>WOv#IDt5&%-U5"
    "5`!vYNa{^5(c6?hRh#C3!(4~Q^2XHJsEHn&&uRWe(|)JmS6fu=tZgPV+nPfu^r%vsX8q@h)XR8J)LQHTk1+fwX~;JSs1N;kq{ok#@?So;kN-Uy"
    ";9eJVN&V_(%<mG$c)g9^J;my7sBRGO$c#PYTtdHNsvhgb^-j`Ual(%$hWxT)gm>5U4J<_t6g&!8Q9#+Ky&86$%WW1&=8b3!8%LNsb35UH&qIq}"
    "2b5g)SW^u)PG39OqSiP)ga?PEG}PFEaiiFuj==p)tVw&@<6GWml<*pa(k-LnT)<`Z5q->BH8)pK+5c*I**sFC$1FYKV%e2g!x=~0sR5c=K)vEn"
    "P*`eK4tq4<Ot^?E((9xbXtcp^G2_;lBg^Q<%EhfZwoI}G=2DIV1<DNDOOKD$<=Zj4XP9p|gv4wt>8pVFF)|%(E*kPRK&^D4f7Q*Oa*J6zSkTNU"
    "a4_Sa<l+YIP3(R2dFpM<dG`h*R>0%aL|_F%d}kT<kD2!2A=7ued_fab-b{^&*Lst3O4z5`ziv!c?(y_w-Ph%gQLcNfQ<Vz!S%sd7<LfoQd2~WX"
    "0OjBfLHbRzc!yUvi5T%GiK&o+BI=5zB9&$EL>6!{#1>A#s~iNN9IBt}I@-xvZR)yTg>DFt2uYgosdIIo+7j}MMX?19g5Di-u_tDa>6V)tiOLB^"
    "2jmI%$8~@d-PbJOpJ3-h?@LW;q@GZ&h0T4jxfwXk#y0(WPLpb&mN4`NR$azGh-RLdGHn+!d9|5B%0zj5%A<kJe$%h*(F`silj&mI_&eN^r}N3;"
    "Ze_k0%|@3i)62!m1XqAuj40`J<!-e2%iptId({eHI%(TlzN-aYECdv~wkYx4PHd)GJFL~>qy(cecJK9>R6SiXvnXHB&a!`XpSO?S7siupRXO!Y"
    "&+&0C?2Z=3R(Dpj-b`cd2@SdWm`M5-VkJ&$0I@~8MS!zbOTn`HNS1?#C$+yZX?Z8<%+*P<9$5jp>1C)3Xk`(tROi<-hrx6#+&9X-@OI?BvD^!B"
    "bsp9R-em5Dx1;WxA8;@Hc()iS|HAAVz`@l0&2m0`pZgv@PvOq!eunSiSSUwCeIH=&ecnuO-MPr_%*#%=ymhv+Z%TifC$uQInOcBra@2}8mI6?S"
    "A@1Fa_TI9BpMWM6b6<DqU|(N42yt^?rM?%(zPWYK{h)sK)z9U3t|H8Q0v7N$`;g8l;|#f!(BCL5rzDso`u{xDm->AkEylCq#i+QOk*x<#%4ZK|"
    "-FbFf<^=cKVE~)a;9Iyt^LWz!GMdc^71_!~_>&E+D11ajS9^GTYh>U}>8!=x$X}bSPfAw`HL><`dODeYHvKtSn-&)OiRxe5Lx|R=%d0y=dNvxK"
    "j%Gy6*TL0dMmGD+n8x%QcSITnC)?p#3q9hvBi18UlzUo^Sxa1vDAm7BxvGw0zwB*4@9htseR$E5_VTx$;Id6M+cM6V)9$&Nd!DBW72I^+H%6Op"
    "*-IIhFur-`6QUQreTNdNb@)1)fXkB$V#HQ@3T62aNSdCmu7Wl0&GAUxose$~&RkNqvsOBF&+!Kk-_rTk)@*b091NIRi}_c7x;B53fM<<@e?Unt"
    "r)(>4r3q2;lJLfnn^4zkrTCjiM`3L=F1)RS?i8YZ&v@MIqu;!yZgT)H{6i(X4M)@9s|`0bXpP%ur4Wc|wl#Ht&;|Z6?rfNCV-`mR-7DLhCh}c^"
    "kPaYb?cwy(<otX%yW@)Dq*6KVe~25WlR2+%()c}^eYu>>ihja7cH^mDXNk?35*zwswd>e!rKHuEuEq}8-mP@(R<lyaI-YKA`C04f46QLcWZl;m"
    "My+dKlg6z(+1w;187g5=&NdT1seu%l@bKTp{C_46yG}*ed-<RARW>V_tCgpp_J101H&Epk)TEIicD?G(aOu;W?6FlmUNFP8Cmi9Mh;Giah}yHL"
    "6xbrsIi^{T`EhWPVo+<$wzeQU$Ds)W#2yPiJ}lLkOhBrzK4$Jwni*!!Y-S4Mids!pYHwE5Z*XfYY1mEN9Q<^L+B*<<gxhmAbO5)dIxYg4riLUU"
    "f($8>Lbl=MY;ZNZT#UGK?7yzTX2ns!4NSCkm$6FmOp4a_1_R;0WqUI(d%~+D?aLX#4bN#P&GPc93Bl*YVMv%wKA$b}%$F2KMyrI2tFz&p#$ud0"
    "tJG(8b%(bk*hSLt0oz#It=>1L<y)%QpBZ^7DQ*Y-*uJp^3p@&x%<C^;2X8t0stro9q2sCvS`i1&*0i6JUO4UUlG(hA3$7T8S_?ZmfqRiu8b_^A"
    "dAu~0&-|7l?x$0%fsL`6)&<Uf`4CROc(}$0PT$(bTK7<Y6>IyqCnmBoCxN{53u|s;k#AT%Z74~USy36Fn-yPPuK{$wvgwqv!)rAjZLaW?QqUIt"
    "%I;Dv8o3mWWHh?&1%G)ez^_k{OH(|gI2#Qut^aA&>{s@wYteX1(RhsJJ?_Eo7x&dyS4$C_Kv95{Wk?;dnF(J3fl*W?XfRmE>xG<L_)6|HS$uU<"
    "7F{qu!T)0lBrypE#V{+~w`IH-|MNO@=l^!-|J$MeBRlku_1`)(p=5osMN(sw=?fjNQytlTpBr!2%Bo9er8y|f1_n;AYp0(zB^9QFb^&%mbDkl_"
    "u^D`<u3F1|=hMdDd#LEfO0me5#pUJ7{9<^1zA_<mmXy$9HX2^EKdt=b?~XNn8`_5MXZViSxv4aLl7*>OTejy5yDeIdHcDaEq1eP>f;3BN+1Z@+"
    "pgW~0POCMwt|nq%o-X?@>Yd`FCcEP3V=_&euE9O?c$cEFVul5Jw+Jr_@PXT3OFffGF3aQ<GI@ne-m*--ovB&K<L7yfK*TQoU>Ty{oT(m1&5m})"
    "g6Z{%19$T*WLEmdd7B+HDo2l0%bl<zgxa0Te8zVzXNFm~zd7ypc~R8%m%>)akvg1mnthqWk>hNmo>$8ApmwI**VP`QwtcQETq51;RtxiU8S*OR"
    "J`OEqw>j;LmJF$5eI<=?q|YkA$M0K8F`Lq5hf5SLLo85l=b8U1(rumjucgeJaQkB<e--Spb;d{E2nAJ2M)%vAP==JQqF0MSPVqjdTRRoaZ6ImE"
    "ld4I@aC6|uD;n-dHygs&4oBSrnh#)IH*??Q-MrOa+da)+o7A}J(>#A(bkm;|x|gGu=2!qKBL^;n$xkuS1iuCh=TzK62cA>6%!xd-h}6^EA_-mP"
    "qg!&EY?_VfmG_O^&2rVw+r~G1oL15><sqh(TrQi^eHhbGJ*M&2jCXry1i_z2_*~AhG1q??tFUFbG#%#~nBzA8_8R3qNA^yttRVE$U9)hY_7bgW"
    "YrZY4u7uWClXhpDyG3Jhmb*IlVJxc6FzPzbbEmT7>#C85GnpF3TMA?RXY?k|wY5Wy#g#nE@zgj#y=?5dg?R1}V?LRvcCa-b>|j40$(cd|Pw4mX"
    "Rk<!0z79d#8?j`sTIa7R-)kUrHt6e+zkq9~z6$6v!@7+B2uo$zbU<Hc`PkMl$M}_Ae&4u$XoF3&TWQ`0s-;(ZNsk4V_c^J$TI@K(zwTpS^IGl6"
    "QJ9;9FVH#_o7?zH>JLo<_GkB!*zK_9WALS>_$r|AmP5%$L3tU}J}GK{?W?%Y+DdI(|7aEeYy}GhDRPv++<!-45KRr7*2oQ^8k?cuDAyA28v447"
    "#pPmno{BuB_x*K8I5FgBd9_hUI!4=xE!;7sogLGvAqr)f8JoLBW3zSY8j_|iCb_IiWplUHcXv1Yd8k>&OITa!cr96*l{Rq5S`>xNENpp@K0Pue"
    "S)YGP*y}=5Ae;JYJ=rjESxlaLL?gu%19-_OCUbW<{XAOXS-{Hp{APYeHC!R{emt73wA*di!KAsl88~^68Oe{@aAR|LZg{TU=$P%}TDH%WvB*os"
    "Pa2JBil&BN^gGAd6b{=+*h`s0oaUy5#--^%Wpj{7OtIZG=ZnV=Cck4FaaMCLKh<(FJ>4H&oe%GR#<3)AIW9!|=h31+S)7j$O-0W>BO{dUUhjS5"
    "$VK!v)%<QwW&garvp3j#+aL7y-hTM`<=|lZ&AZpV1BWRXo=z?St@bGRZqmk)y35V^Chipp??%Ia9PsKgAJCXyemb9AA=gi5Xfc)d(`a(uuwFcv"
    "xASc4cxNzn);wGjM|j;T6828)VV}-S7QcP7g2e8pCer~sWLg9>_I0~JDn>Z#^k<`(sfBeSeY^AN>EQI{;^K}s%}d+A#r>U<AdS1TR%-?OI{><B"
    "OesfV92Cofq%JyNCLC#^sliJ&!^IB@bk~wlZD-a=TlX2?szElwm*+D`8JP=?`;jGAoncOswRv$j2A!js!Zva%xi9AnJ>e-vR)x5kHm0qyL%l!m"
    "I#1GE@XI>jzjkyDO|PF!KV42qh!-?_xoaz>fLg6=Zmk$3|K(H*UQ3F_G>ZN<gkmMz;8O}`W92WJlVw~RD}Os(`3rCXcux2>R_uR}3P!A)f)gtZ"
    "=Fjp};(al%5{(ryh*wM#Y~-n+gBJseh3ZsRskO<J+L(<{6+(_GI4gev+|_8tvQe$W-(3s_<<-%gi*8MO7i7vUOOZQnmGiW!Fz)zo33O;l6#68|"
    "EA-!RWjsVBxs}>0D?5vov*CPYJ|g>@q6z7ILiWVUr{T?fG~f8I3Zjnq+uv4Ju#LU~Q+aYeI$ilXS)7rKeg1s6qRse~%kj$RPoGw9<`{H_r(cHC"
    "PXu^*g`WC5Kcq6R;$G<h_tE7I2?jgmfMQ%I_6dgI=(Hw>L=Gw%i#$veiS{M7=T^=qA7{ha-G3E^h8od!+|w;N>geI1n{PGM=$<1d8<>ttrbBw#"
    "Jx#M|ugH$%UXe!R-dAyn$rmqZ4Da&!hkVh3t>r0C*N?WQI#vy{wlB$ztM0Eoa$Klm_|LfG{Nkzfw}v|Vwu?2_NqhQ+8syVY`#-st?VBs&!pKCB"
    "d8hGMP${y}Jd*ER!Oh$>^&9;|S)A?ZGg9>P|0W)gI^io=Cb&Hr8=SC8&qkzI@9dM6H==QjcauX8mqX(^00ENEu*Ahzfbr4E^h5h>ay3wx<bZfa"
    "!_C#`6fP%|D<<;V?Srm9dxq&19A$Z^%X%h!vntOji{q`Lh7U)a;Wln{&nA%Zao&kF<UO?msR7w&)dDknEbt7<(bpna)1)mmzpWA>zfXkBh>(vW"
    "LP7Dtkx9w=SzX1OZ!l_pAE^v9wrR^pu~#sIU2xYeJ(rTERg-9YZ~OJp!Op>;x4-{(-w14!d+HtOF2V07k?tI*p?UDNFgV|&zc*^VbhL+t@o_?{"
    "SDZHrE6O785$KrrnG0Zg;od5L!Dl1)*76tZYk$Gp%wO=?sC)a6zhM4)Fh#@V<{1=K$z{-X7#vL5We_30D3ij^a~HzT>H8sk2Y**D3A-2R8_#{4"
    "_B{CF?RoAi^&0R(z{l_dyBJ!RDQfS%%k-UeZ<OoaX)3*htT!*{?zay+X&`AT-absyz~hfN4SfEH(jefEFbzWf2+|<p4?hiJ{_xTu;SZSx9sUq-"
    "$)%5d|IN-XsT}$AebC?Dd%nH@9Pjf=3ip2L@AuyH5cDXxvv;t)#~~YdfQy$A8RR*#xRB!B^q%j0c!N-sg))G+tM28Ik)H(3Q>to3eo|%8ox8X0"
    "OZUos=I-#3%+Kx@;eK?7%IA=V4vzh>{2IuGJ5bLTxQD{M67C)K65+leb#tCB+}m{EzDz0o3is|mO9|$SND1s?N>Ib}g>X$l7WT%iyF)a6DfnU@"
    "m>Dvj0vV{64N{%mic(T!5<Zd*F!(xxHwm=u2Xk)S$&%+a$#chEqt(Uo%OmI1lNR>u{16PtA+AVn)4{zu(}3sAgSZpOPS={}FU(bS=6;0sr*q0R"
    "n4G42?jT*1tZ?T4w!2_Qne?)aiPk}{PZ7o`CY3HSS?)opdQN=Np59yxjGjt89iianPz8(jM+{dZ>b3ph=ky8kT;B}OCyP6kthywxI?a_|>Y%ve"
    "slas2$FmUzp9PIepU(;r8i0@gsVoM>io!z|>Ya<r@mPfi*J(gs+x?fHZf0Lb8QkDvG@K5MqtZV<Ud_?3P1>ZCBuv8awm#u(I6Fl)iWrnp5PJvZ"
    "+^O^xr}#>Xiz`J}9@aw0u^034<QAU;n5xYC0Y99_h~J){9%2=pcYqUN$4C?N)6Hx)nl27-Lm+_#r6{SQ3NPd^ZuO4DaIqME`p4pIHc~{CV+UFi"
    "=6V84pEUCw4%I3nhl%}pKqa1E-kc7vu4b3FcI=!_8BD%Fe!yGn(F%Q=tdj1Z&i0uDOwh&Hh~!{#IbdsbL^e-v@2BUz*V{+U5AAnv5BmH~`BnOC"
    "pncA`#ee~}Y@Vt0q5bChPg$noNROi^i>hUY=)tn+DuzMHlu~i|f(HoOzM;?+E?di@DvKL=<U!s7Sa2V)7Sluc<kVjbKM#gCi%XivPd=fq3bj;q"
    "PP47j$p=T@p{d@XGnxjv2YnIn!*lAwB*~|P&*Lj-5KGhcpred-+LBMj25yCXDwT`<r^~rohIzNM?yW8KgOk(IkVsxUQ~l!wwY7RvJs&5u+DnhK"
    "7k@oGkB#@ABmDw3zjN%Vhpf$W!UX6MfbR+QWDSipDaM)<qYYV%^k;C4L;8o<&_k*U9w3<QbKU{;PT-{5ols}1vlU-b;Kvk6rt_1OsAPm321<M="
    "q<4ydJAKl|SWj1?wb)v;dgAGU*f<mx8z*XL;8U4Gsbtd<gDtWgM*dU8)9(htNPlVo5#xIb0>21*fePc7!=4B^2Y(=jy+XO-3PNfOQe%*0_k<jQ"
    "55!R6co0qC1J|FD^r0RNYH%5LBB2tQB)%JzrYfP11X(IhdY+C0X&l$-#3l;Faa`>AIu7)4R2Z0?(qIchX`(<R$N3pHCUdZPAf67k6vs6Gm|2E("
    "%qh(_#U;%%W{_bQb4RmEaYpkAEu%OD+z0lBqI1=z`uNyF9|cq8nzqe0?xZX9m4m=jlPpy-Q(BYk>7!pvZzWwA>|D2+WR0C`Sd*-=tBNkiF1-h_"
    "C(DqVgJ?C0Eoph1%(MmR{Ba=It(h8nkb1c@H+8;+C>>fE;0zSHr`J6cB!L0_P_M3oI~05{Jv$Aw1g5ocHZzzW^=Vu=v!v)lOk>U2R?8NgKB6k3"
    "+fxMhv>K`_pr>eFl9ZB`%1ZB=b&#BlaY64KV+=TKBrbO_6(Bw7$LP^22wmLCgQS<kFb|TBj`OUfu45~aG_xE9CWNQjWe$ti=6wqo>OGWsn00*^"
    "SrJhDu}vpou#3ZpAQLMGh6mXRtO!uliS63pfI4uTK#$)n8>t!tr@OF?`~v}I8_P9k?@>OKm2GvG)gp>f>rw-gTW*Pb-G{`s)9IMei?o}hAG4i#"
    "huP6OMcs+5G|TTP?U$YNz=R6V@8kt+-jTr209VLzXk|H6S?(zg#Xrrnri8AACzGkz4LkZUi_Q!3h%Xdz&$Tl)ya#Euf}3sO$vCEoj~@n!pTwdQ"
    "qc3C-lC7Q$o<gO)y8j-|rexi1tQeS;@#LIXy`qoLoVHi2B${R1U;#h(aQn;OnL8GN*18)nvVE8Ro2f;wQU;mH(98IrLF5gP6$-~nD^p*$fX#*;"
    "3Zn@#54<)<sEB6XCRThui_hL<H&yXHt0pwF-ob2K*T?3CMZnV+BJDNorfl5_XT1<%fj9NLPaBlY7K*K0Y@Y5g#yio<;~1fVwc;~$I|?1y(F4`a"
    "$5*81UWm0FVGR|#%X^+V(49?Roj=R~q;K>c@PlMz+MjES8;@1#dl#!Q10tm+cD}e&(Up5L5jiGZg4IBpot$3+&_2MOY~)kxxT`N6wuqAd4x*xm"
    "Dd6q?a-?*Al&<1}fm)X?$1>I*uR!>JdIf_2@CwN9Rlxt(RY2BPK>qJm!24$_P`bR;K$fGu|D?*we@|t-e@kV>|34~gjgb8ZM#x2*_vQC)E*@A`"
    "T3!9v)^Q5pi-$#{K{gRl_lIDMXYg_|U!=b^j%hX#p4c#4nf~2X0VHA&Yq?C6R-ac_zliqEbh1#vhFMw4mbc*HH@ukFEGbp$%GT*mysW<ST&=|Q"
    "U#8~1c@^RdD4C{%BP$6ZBpo10?fzM*IsyQ10g!D1Qo|LO+e?YKxU7*a;=g&jSImxMr8-q7Kb0F0By&7A{m_2%?&raq=Yux~gV+0R5twn4IrwQb"
    "AO<~=j$TdAm(yuBS-)=n1PkX#<%=GasGGo&ELH5^zAdVcv6rI0eFKfN(P*H2k(QE~6Y>goaxB`$0U5rXymIdHO};e=sg!NCXjFr@0==c`T0B~9"
    "I8chc7+!gA-uW-gRHH!>*JyX*wbIs$<DhU=1@WznW=%$G#a3T$(1dxdhB($kr4!fbyh51EOS%?Yna!&FnfW3Ja~8auU(s8Pds52+b>_UWZ2Ki&"
    "POS%k2iwDWX_C4uZxqlZp+XR^`Tctck`bmY|9siL_a_SXF=uj0+iu3gMK7=B6C%Q)mnpN}u<?gpje;I~-5p~-t3}1Z8b(i83n6-tu`moj&gwBN"
    "(H7swI6G4a4@G(`JJ>>(osqAWdgw1cV~&mR8FFmU!C#M~M_9oM)m!Z}ao1aiM(15`rrMc_X3B@+SjV1VcAN*X;7=2A9U9PJ`Ke2kpHHx01W$#A"
    "+1*y&=*(%*s;gt>oAnh5%N60jA^#1+tR|f0-&d9U`<ij(K~+z(;PB$qS}NONStt+0H-7oAUdeiE1?a7kD&@j$Y^C&dud2GzNioki;Z_uMiN>tE"
    "@hV|4aVc!M+;y*-u{;9R4p@&LAwFi*7uo-(5!d%xr(~X~;rsFXsFlr8r@D(;Mp(Q3T2n$D9Ghq5LPfRE)zx#hGHrjY%&@Btk0r;hoxPp@V7YhK"
    "O4WM<yWXwHsN-6~pIBAY6*-$+nKx60miHf7f|G?xR*R2UX(1VAa)Z|;&1JNeK~rrb!no8E0^T_fV@QY2WbLxk%xQRM?W<Rv7|NZpYM@j`pbNby"
    "m+AgOni&gTkO~dku^Y8RH*WiG()RdeG1>0$V`2fW2$ht2(yf#K7rAo0x8{WT2=>3xX-bzc{wq4X9$i?88r7_Qfb1E??%SO`itP9HdvBeR2hNsw"
    "T3CCB-nG-q-Z)#SD6B<$YmH)tW+{WSQ3Nlcx5{3x)ZbpEucnfX^}wz{Nj<B2W*Zfy;icq-gi2Z)G^&yoc&i9r*lSVC0a;d<f(1;)a`U9x+8cV8"
    "R6Z}o-h`p5AE}A?Bj*TJ!0Za?WlD>;u*$<2yMq=c9L}J4VN@!zTa|xkBI1_uO#hi&mc#h6YAKVaT$&^;GSq5bO@RxZaXftS3*XtZbu}QjRbO80"
    "E1Hd(9g$Ysp^3h3E>(=ymdv~41~vIdZ1j8-n;)#_cRpgrXHYr#{85~wSMB-u83lQN^LPiFnTXHG$<e(#c=61W1{<s2pGDfJqV>F!R!yutan=nM"
    "cO=tVkmg6R_Os}g)2`;@kDg?LNAiA2szH9jSGZOyp#3(N@ngP(AM*$JA-(VNV}30CDnBUJ%lIL^I({(71N@NQL;RprgZw1LmiWRtD^8l*KK_!H"
    "7MTdZlN&xZe!c@H{S6QHUG>tGMlmn0j&S=*8)a*5d+NrN=j!g}=iuyfu_-(Bm)l2qAzqEflNqigd``8Eg~)A?(wNxIoe<TkX&w%odu?1jZ&;Hg"
    "Hw$g4fuhC=v0YAKcyud<NYRBc@A-BtI{wS{@apRPZlL`38Vi@E5-nZ+8d)t&f!_X8?@MQ!f$W+6y!T@J!|VRw{fF(>JN+XYIxIljh_;GJp<c`^"
    "I7lyyU#JRKA+)P%2~NeL^>436vk7jA9-bdTw$L51AUPXS#W#u(W!1G6kgZ8Yl9FWOXR6k%*)ikU{@&>8j!Ae;@r`Fr{mQ^2nEM}D@w}m;LPJGA"
    "Dh$gw`1bsC2?q;{5nsAx@_(@WFKQ`)eoOP&`UR|PDXG$M%T}~Z2Ti~H%UjZ>`Dra9=YsgQQJb{=Y<~%ZVUR<^uy)Qh%#)I(^hj^=z^xtiS=E+-"
    "^JU9Pc_m-ujZ$`jpDjuFj%`(@e)=y#L#C%*Myj~v7b;P9*Pks(cueUQ2dDoMG&rH39YS2f^@<1IBEN0B!j+R{rxYH6CC_s5h;`+E3BK<wU}N?B"
    "pQ?VPpzI~l_TpwbGP`uP256=#P2ET|7%tNhWjM!$Pmx>h$oct)P0WPJ(!hYft<(`59*Qw`2DR1L9u5!kqY&>DN3JfvHl(OKE3w{^TyEjCO>S%y"
    "qJOu8?8g6fbXv_^3zjb!lvWJT8%?}kL-=0FpDu5xZ=5=Xb1(U5Vh+Ygr{-Wx1<V}Ua?E)d4WZ7?a5Rm_gX#Qgeuwr;OW|+QEzkBU=Ug<(??9!W"
    "+j|Gw{r>h(ulg_dd(QXq4(5-;JeZeo4-Tr5$KM*CI*`K*)V8ip$Sq&%XjGo2PD%w%%~>4{R5`-qIi-_1c9qOw9VYM*<}jOM^YhEa08bwcu*&#p"
    "aB%g)oVF?&5%r*rMdh6VZB_iOteU@3c~{op&1<04sdqBpk1VRlZTqaowep$fD(lnf1EDI2zL7^x^--nGfulK;gWm|6?7McHtcf!i(t+*ZpcY&Q"
    "d;vwx;Y!EsDpg#LuSELZIz^6yF6sa#+&@1G_h)Pj)t<3x*$1mecs`qWgf*Wf@S8F}ijPTMU!;}Yl_wQbn7H(_Xr?k+tL&MScV>v<)LN8o{Ve`w"
    "1u1otCjW$QM>K6Xr{+``*F8naJHlDFfN4g*#g4jLskuL&CZ{9W(v?O*U((!HhUTkl<uz{ixu{vmdoH%n21MU;oLvd2PhrNZ!;TA2ThZ$C0VXzb"
    "UhvWUJN2eWK?;<lQ0rd_oI9t#@`R8nVR#|1quNY)|Bin?idOpNiA6M4i|&^<WQxtdO}w+agr?i_^+)JDMCh%3djmYmH9@#}6&Q^{v~tInH592_"
    "Qr0q0BsQPR&Peimga}PYPKPQzdl=qaLs4b-Lr0qR6{I!Y54#k+u82RpY1<dsD#(*`&zOilzq2k<`#y{726F?VfpeXd(b6V}l%+^%uOx~tb%-AR"
    "Hk%G(z>-!vz+d9I?R~T*nccYk03ZhfKiLtMGwSz>1XX6C;`Vtqk$YTyXg_=X>R{*BUeoTdAKEWo^xwXCanQ@IBOBz_;J^)~SAd5X#31)xV?ut2"
    "^|_KG1%@8-#cmDv?4NHNOz+Ba*0;{M3+~-nhUc8)ie&9MT8@9t(5M6Ykzl#|3Xcz&0f;@AiZRmRYcR|rB(-d_`B6B)g2g~+Aq8l+t$L0CFP5Tl"
    "Z7|m4g%Sqmqw%6zu!??c=?q;(t=?;>;x_L%EJ0qPS%Ir<hr-cyRIyTR`5?t<J6vm+K+_cExaJGn6ne~azv%9FF~(XX^@A_E>!}EtFA=}t16<kD"
    "D|ZEP`v=M6C!8|{Iuz~R0S`*#yB2=pHHBLim5-##+%N8(`v$`PlS7$*YQuOT4EUfLqM^%s*H0*}W(WDad~peZ=^gDa$4VV!gWItzgg=$#=|}D|"
    "Q5~n1{=<FKq(4>3v`T8GpU42q!<)Dh?*(*-W1y-Q2OpvNkrU!eaiRFU@GTnh^}0Td4y_m5CU<&Z`kC+Y7wIYV(HA2Ry6^vtq`c$rC|d|Ue@FHF"
    "9buKzvJI7Gq!odFhCu%;HcQN;D1Gs(k@&n6wN3Hm_-8Hp=F3*LC)s^3FRUYrrxlf(orAjJOF8Uu^5V)LFuqEj{4NV)f;5|?CG&D_g}FupGH!0?"
    "U@^CE)7a0!sQc5b;?z#v7RpLDLksSPq_}~*_}jqQSmc0TMRpQXyQ%2|>uZDVVjap@PeIuL;n8t{N12U{-D-!htJ{G`Uu)T^cW-U6rV%;Kwn*}n"
    "z)I<sU$Q$C&ZZo-I!}9IT?1`g2?amr!+dK!v37`KSBA_34(Ap6t9am^6>Sex#z$rR>yfcyudaieRbP#wMNZc5)^_{ZyPuR5%b$u(U-I|$c0|c1"
    "q-9;5*bbYObcgv7z)GbdTCP_Bx@X)bXQoZw;E>*%zj@p}Tdg<HHeb3*0l!f<h3yD_Q^{CL89u%j!Mx|Y17nIH2AAij(9twGyF+)jVx@^Sy)5<C"
    "p6j8706(77Y#v9{xSug(*I-^uF8CS`;btL;km=A0)6dzCq8ct}j?#LLwnwT$mKFU*b?kpYsaQpuZcbuOrvE4R%zaazu`bto`j7hunI-SlSXE%l"
    "3%yNBLng*ejJ6}0ZH>Aw&;&n|PF<_CC0GBOB@sWjGWNW{fc&OO9C)+tZIL2&l>ZEneoBjgEllPxrjr~vPWMF->8CZYulbzs6;+oXnFrr3rf@5&"
    "E8{6Uu}GEd4n=n;(!Xwsr#~IvHUE0DaVU;SqyP299g#vG;uxaE$QR7V`@u2IZ${L@Bc5xKHqLZbw$e(S)Kt%L?b<X`3%*s$Hw%DRQ_%c(s(F86"
    "DNwXp&{WCR-3dEka9uA%de^ej3tYL-vaN98uZ>DI`p;Rh0Ck&Gqe9svS>5M=vMZIX+K#NF>1_4X4>xsZIPS_!*=%>{pKsqP30tx)giscto-bhP"
    "w|Q3@MElnHShmLYadK7<L`usZ_hGo@29iBC)65B}iuf1oK<jdL8q;3nbyv4lXLv2I(HzyGmDNC2rgvFF6YCfQShG20O+A+rxD@~a_pWYcFo3~Z"
    "%_U7PC%=&H*(lw2pQ)SRUV6CQ?Tt)ddgfBMd@6Y5=__Ww^24Zk!mo{O_rk?9s_rXyA>0q{zI*B3xTo&O<*UZ@@Q(Gr>vUV00oHQyMLA|LPv7b*"
    "!fvl{b+o>TY%w^WU8JwF5OzuOyTJG;*6DBQhf0)QY2Md&^e)cyeMy&jgjzqn$s_DrjZV##eI%=&&eD-4U^pKAc1e-xxsJeg>&4}1daEhmh3uDk"
    "Px$3wMrk%Zjx%}bhCS1{D)3c-TMJ>a>w|&(h%3u9Kh%=*WtEXPWqzHO`86ssCgX!bdCM~O`|?L|x1B$JPq+08xcb(LUmL>h(7(bB;rr=@ZY!XV"
    "R@C<0pq;o9&%WbzXz8{)vAXc#*M`jU_$rUzj@(vAe*!Y=B>kV|l5IaU*}N=Uq_TM^$|rD-it_ACLC0kBIg_MJM2(M|P3WV=83>I}^r~Efaz%m3"
    "73f?MuE%g&?HKuhSh^^$m2f8HiL;VIlcycHG7v7o(N`;`U;2?$#)u0;u1;2|D9aV$n1S1lV)~zokb(BBZOM)sn5<sgH#y^S&ctoU3{DwQN6(G&"
    "Y#H;DQZ|W(YfG>bq)K9u=ex1VDNMdjC11q<w|ra)MVUf3sbrF(lnW1qa}KYZ<HY@~EK?9Av~!GBV&Y62M|I+4z(c0$vC?F61!yeEf@DNVCbgnu"
    "a`-BT7b>|hq9nswQ8Kw8v~5)6yMknLfNn@cOzrvzNix~c>OrisRpqEGMLHKc6U$y$5uvgG=^PTpFlbqHyt3$+9Nc3&;Gn38j#m*Koy#+Ml<-hi"
    "E6+(jzP(p!TVI)u84+)2y^-2k>FJHw_|1K#;`PxR+)g?d#}_Af>zjUYI%l7had#nd&8)wguhtqL^mi+Z#RaEkkmKJBY_5Uk3}S2SVo+tUB3i}t"
    "a(3fVQxjQ1rJ`GPu#7ezH0*#vlLcFLT9!=>Ep{N!#=(}ImSwXC>}phw!isEF;TWA6&+<=|T?bluyka2_yXHf)3ZE?#=eT1*LbR_;Ajf^ns~Gl3"
    "zi$QdSM6<()=En{TiC!^nz074F?|YA^#$lAtu3Y&jYAcJfu`Jdwu|0#X_l5z^}SvAeJ%MmdEd!nQ~Ox-kEMrt9%q^V06o+<A5T$MKt@r)myHsw"
    "zGV|p0BZ?T+ylAmOUPQa(ubFpriG-w%;os9^0)ghm0D=+=UsnYioC#94zwmkUedChHfp6h_H*rE*TbaSEmW5$Ls-4ubib@FZ2T2)yP!wlLU+<?"
    "g%7FQQfk~WGKh*yYKV&XRdPBgC!0NNWnI^Dv?+zZS@4`$&vPD|SA%bEdU<0how=`m3)04l)2c-QlJcio+o+3zFI;=nO<y@Y=XkE{zF)Luff3!9"
    "i)2N2@K;+3Z6R<WoiY)A!6kW1Gr-PJ8FF|pcmQ5h;eBs8ysW_=hzH;qe+MQ@4xjuOeE2|p*$7Vx;L$_Xt%4`ZsV7@YnROX($B^QYF;@o1Y%5fj"
    "W8PNM%W`<tEFK%{VKIwm_yaRHn^&1EG{aPeuq6-1W`sGdCvOUzDjc%KEiCYkmw^YJY+8v7YQ{lDWOJEc_##6CPGDxj3-AQ|@2Gi01|AxN9O!ar"
    "38NpaYXjp7L<3xe1*B)DNV%2!xn$*DkVX6Z(u)%>c&k}i!rBlXew^vfSoIE_i=|1~LfQ5MHy?Z__waUU?gV+&iL_-POX9bDPiY!`{oo*b+=t!W"
    "o*%zD`9VGEnOtgtMCU1635BbPC`+asIj>r~aklg#DorzRwBJfv3mlqcsI4y1OfhZz9$f^!>6!Jws%^^1|4H+-ly|v>S_1qNMrs99Y0%NUdhEz!"
    "gFo7oRn7drY0X+C{D47ga{X`Gv{@M$U1~W{#pBa1oFnW4%D_vEV+Qy$_Hh}3?weN3mU#Mr)m(;NYj^&X)m($m+4zz2Wn2Dh2_S?ub~}Upv!;6`"
    "bJcp!Kz_`CFJ>!t31b5@%s*>D+nF8rLb>tUN1d#7Z8ebU6N(r51maiqK+MJ;7kDzqcMF3jpG33{!hO}RyJ+a32we}$FTvDjsG>J-&S-e=;Q|UT"
    ")YNCG7NK9T(ct3Y671)0>T^^JP_O8i+r}?a*gV_j8HEeiSTsd6cxL3noF28H^JY5iY-F!kZ<7f{7%sXdEwR&*Vp?pc#l^J9PK%0Zp`8{M(*ip!"
    "D5m*#nqN%w>@=^KChas?OcQpR;51_yB%A5Q>gvTN`25r`cO&PaARbz-qrBvGq0E%GY4!|)*t)>v7S}OfU~#CkX@xt+(yPquh?IMt+Z}r8m6w<D"
    ")-&EibvsO7-CvzQRKB0Q^sSZeMV1dQ>kZiIGA>Gs%SAB)N23Z6oQGd1FT@-iJkK5>nk?q2;FAC0r7t|UH^koRvtimBT90D=;+Zh1mYlkyjJnU~"
    "mmg`g{XEP)sPOPHmo2lH#po*i#cTK-{l<|Z_Svu$Lu&W4j%CWOz4XX)f03Z<PNu&|^Qu>Wh=6(5>u!Y5hsEUFJz}Ws|EIQV?`k7g^8fFr7&v!1"
    "-EP_R!|%4ti3euviN_E-FkCoZPCIUhxduCa1c$(W_WhNle%mDXv6C~VRgy|2sZ=VJ9z~w_mh4IdqRPA%Vdcf^*yg|5?8)c<u-Wf6|6;Q*rtsCp"
    "zIlA)vnP+=Sy7Gu7Va*~{ldjpaS=o84PLow8+8746+tiAv)Ii)w%OX;y~(JySoQBuyw9$JeNLdCvCCkKQ(|6|$Febdjyt8g1WbPo_H)tfkLc%B"
    "0(<nx_!?Zkruz!6VXS3s#=K8Xz-Pm2b6D6cuGd56hagLV+;keQjSXMVY2W<9;6wkTougN_(z%c*pHB1|8-Mpv)yL{sjC2rYx_*PNL8C8eoJPmG"
    "`h?ma>h9R!Q#Qk=j9Y$Lth8w^_O0t8x=A_avnRSeh+!NHaf%KPgp6M!uXiFzs)K^oB6oG>%S?^9$7g>rL!<k*x3t`x#ju-TMRA}>TQi@b&1va7"
    "=Jy&^*+->?KTCRPT-DJ;E2kcFJ)ol!Q#x=KG!8vvvT4l3Eh2B@ZVW^3BjB&cv(Mi2_IfkqQzgju!utgQAv1ED>py;?4P{Bsp7k2vMiR^-8KqB}"
    "3+SaP$*M(O-uL*IgqQcI=k~~vA0p+u7<tQ`3h&%|zB|q5C2BI2ZGBB+I%MsgakM=J2|@~#yx*v;3+m?eI)-2^PhRP0N~!oyXODM4wxXv#sJSg_"
    "(Rq$<i;r5l#oM60)#Mwu1-b*jJj8(G>()?j%ys&!9+mk{Z+Zncu*EYj;fWbKFw=0{jyfcpZ6wS7$wm^7bL1RD>u-JTV{39f*U6?=Z*@$wc~lG?"
    "e{1v2?wsh0{7$Soxzc;1pG2Z;KM4(AbOh)QJL;<$^;9CoKhafR&7FM}8}hLSjFX}hL(N;P>>Gz36}ek|#<<2%nB2+Bx=RrZ=ek*9Hnc5*gzXf("
    "x+T(yo5wdxf9j(`;&^5XW^IAl5|((GImny@THAnIvpW*F@b6G%GgKJ@h!ul?dRkNSM6Kj%IBJDB!7`U<zF6atb}%IgNkXJ`Hu(F^R6&>I>@I{Z"
    "nGka_Z9o22#F0oN-WsYWkVvV>qkIyvgazeF*m&}FGWNL@-CmNDV}#mWW7N(H;-M{?&H9<=gVx(d!jz^^%Jw*(JyAX<Ek1cle5#q{%F-Z}bvM=)"
    "iRPlf!(`)+)m>-m3%Roy%i+Xx^uu>+Y@?{h+b2k3I5|z*(YDK|ZI^mJDnsAasDvm=o=vTqJII;0s`1{9@F*9d*+z|$4Bc;5%(XI2P?*rha#GV{"
    "-5C)P@7Ja1*C5q&i=ajSZIi#$+YpSV+lEAM$8gLs<<1)$cP{va^b^Av^6|Bkn;Y$6Oj5;o@NMb>u7lVLKT&!tU=MdtnBQ8TkRMxexCbFZYQ@9A"
    "YqOTYo!4MM%XNZcD;mrbaiLj^a|rrJTCm<woZw12_i0jjON{tXHqo~g`?h1>N&sc_DPF3SSfsfGl_IT0Dk?F}<yh+nYo*0lcpvS*9v50zexJPS"
    "|JuIko%T+oDz1@XJQj0)rr=f*eth~@PsP}Jd=DZ#5UJEQ!76dbmt$fQO!0K`A@rIFV2h_I5}c8oGUjZZ=Si9As#{$h5+hT-Hf6tvYp|fk2R*dn"
    "&_M{dUS6i0uhoI|X>)y~wKz}L3lgI(b_m+|+8mMzKS|vA8SC&3R?ex+=Vw36O8AjEztNMEp}{*zKtl?y<myr4PC%P>sgy|xm`p3Y4ZXLL(c&I`"
    "8rZN)5DsXPgM&1@<myRU4faMm2WEnFuk(36MMd$bSSMe~F)rYVBrKy`OxaW_C6L6ApM+}zavZgsV>Vr^AGWO;rNG4G@#GbtP(p}^ov%Io%dRJi"
    "I#qw?RP^$a&0^VAUH^Vr!1((lZ47D!L!;x#SB;WfpU?_(6P#(Ml})hn!1_c^S+OOZ5Sg1H)@x(2e0f!P(8E>t4Ppf^qEE*&`Sdh-ixz&OLowMF"
    "*K0QhAF(~nN3e;d6tY38ETK$lW46hU*a*v@)&$*1cgpE)e~^(UkLo(=J?EO0r>uHzjbCuP@D*(arF!zB4f!57jZR|(H9o@C6UY#OVunn986AA<"
    "Vnsm2c|1&zi@rK+-tf?RrfjTMm?%%H6sf(=^V|a|7+9}Q<jWPxa$_XBK2e(%Rb)K-CDq<UMT57*&<gqnFbo}6qRZz;O$;!F+%VeVs*_Zd6yIXB"
    "JkEkGt=OnhW9Bt!b?ZkKi5W3Rqp#EgcP8BrMswKpY-sdTDr-NOu4cnwbUk{{iq^f+<vc1YxOVRs$aZ_vJ^kG>wSrTw8ilfB=lb+7cCGCpZ8O1Y"
    "#Ho;TdUqVHyvLw)ZEzHTVV%5QN4vdZWzW_zw5OS=BY1wfpK%L@RYzpNqX%Rmk3s`pgU`Zm7J+#TEC$$GnD`nq@kiI|1PSegBz|MToMjp+J)b4P"
    "GJo8zZPr6_1c8k>wJ$I6sE{ZTq9P+>W{^z;-p-a_=r|4*$DtGc&@>A4;dj#IS*+gtK_gR4;D#vKM6rfQx@MweKP<=Doh;GxyNW5Ms3A!ZOWG{h"
    ")Mh*58>!^6r1^rqv!&j|+5FdV8tIPSi7;O<OK%imC5kXo%=9mnXT4QiX?J-)S9l_j^bi*gp>1Q~KgsXq|4>od4xY`R2xC|*Rf<*~BUX=7Tlp#3"
    "lC4P6{q-y%OQgOrB?{sa5vo??LD|em=ioqMbai>-X6zo^Jlb%pVAsl3r&cNz%j8M6R<0AUT(v4SyXu%Fvr@EccBmt@$xApn$7}@4VX<^<H`dql"
    "q0nmRLtYqd@oCnXS1@rvJ*U?g{i7DQ>n(cDr=|7??Rvt!TDxf-wWIgm+N@C0>+Kvb)JjR$WWhWnGgyf<uQ99UHu~kOo@S_h&4+9xE<qa{TG^gP"
    "m1?wg@r2HFyQMpB$(}<MOofHJcavqo^wvby<r!8dN;gm|tx&0$5253ac>b&DjvDwM)Q_(_1~f0eVe+dvOY9rOE&DQoP_=dxD@%Qi`9OQ0Q7SS_"
    "!_?-2>qq*KA1Tp&)vSKfI)Sh&G$v)8lNuv*-b;dDl}?)+Ozf6y4lMmU)bbc3=BI8O4M5h6+4b0HqXE`Te!aPILJ9QO1QmSKY+A4Vn3b@f9xbsu"
    "w<|NTt-^$9NTn9^1?pC47#d5}kXBLTQ$Eo8qJ1M;XG|N8I}O@Qt|3f?E@rEm2AHK)iuRHmebXS+)OOq#Djj7D5=sJ)svV?it5jmCwP{%8gM)UX"
    "D!DstW1WKHN<?rr8hs)SNpIV|c2^{%PgEQWp>PzAhqPWHT8UJAel_!2vDr+EGP2v#!uh*creeU(v9icH?x)$~YVx@DUj^Kh4``3bwr$XgqmjmA"
    "Si0K+^L5Tn|FTVOq`wM8+SG{cVtG8@aXm1eM_Tmt-0;A7EhfL-7<n>*?n;zSeww%RS6St#NZYhUil_y$rAKl91{vWM<-HhVpZ|CwaTBwRD_IrG"
    "qFK0%*c|OybqJThUkbM|&0vis-y_28C1y5csBZz^OqUQ$kTz^{lon9p1&hF_7MG(;*j=)-oAw^7{V^Gr_AI^r=4yPJWNUGFlx`gnEkN<|BC3dG"
    "{^sT7->w_h>>IsK79eT%+rE7hTwRVf)lyTsbh!A<!+fU9?^xj{Y$+H@%FrQ93-tZF%{=l}PXDn1+4{QlbHT-XJ$Kp$1yAJ`?<V8jGkBs0BHzsz"
    "Rmg%dqDLZy(KWrwrkAUi%gNm%aSBzar-WO=9!`evd0-6R8@O0pN>jyIP>~ZhAq$$Yjb!KHqZ4kM^%L%Z_}IPxnIW#*O4baU*2_!#P18)2*sw(M"
    "7=U*8bTGso4VE@)J!V~987<o>CY19T5nPm&Uh-+aowSgmB1>|yAu$NKt+lt9C}O4wO!Fvtr0dNk1b4z9$S1DePTB*hgaoKLQH7CylT<e4B>ztk"
    ";Qc!U&?6rSHfjqtIwLkZlWdeGguStqe}oAlanmmq4xTSJ`6;A7xb=+sPZw&LuvY0_mTf!y3}q_TZR@N@Pd)Br*}zT9CgWLFaDrj<n&7Wgqrbdt"
    "wrOI}j=Kj3y{7Yaf<(*aFPc_KaicPRB|9U{p=3eU-R<a)x<?QYW?hR7-DKV8vArwNG8a5i9LW|_uM?JFb(1!28)?Dapy5sDal|#?kDfZuNY>pr"
    "gw87-?Ifn2l?|9YcG#tb%p-F&i+7AVmK42$dpmiYEI;4O9{nAsYx-o1BsU&V2*>I;(R%1&=m@{VQ8ibyg&*3$QPYfTVsdR8WK*yksqT?6UuRc^"
    "zQ6pc&L|K>5lbif)XQRbsOx&_Z=F%-F$}3fXXcc7FsHP_Ii-VT1;z|SA*K*0=Tn{D_hAEcuI%ubpmou`od)lE4}M1>{!N@@r|rR3=i}h!?4*D5"
    "Yx`ZVchc3v9kO|Nwuda@zl@rle9=B?r#(a@0T-CQq5&4GAEd{iLDPSiTTHC!Qe%3)i=T;oS^+<ANZWL1y4>WaQPp+mHhg4cBUo38`!2U5i7`)="
    "(26ms9$2frrUk7pUAwM$Y$nO#(HW@ZaVWKAl&oiicLK(^^H=hnIU!V&heU!SQz<=fo$}_iPQNbiO0It*<RNaYuV->vY+I`6NRcH@%%xw+m&?aA"
    "E?MeSaOt1E_t+wAW8D>p>Ey8ZjY?_xcN41Ll#Z=U#a!|l8zi&on9h}>y>^WdObv6jAjyuBj@U*)*IQr$(`}`QY-Q>q+{kXDFHsLu*AH8PZs{ia"
    "OjIRoGmJd9+lZ2OgH_`NRuT|Zb17ch*WDqFQyNyS$nQ1HnsLw9;MwT#rPd0i7zXHNVd0P0pL_w(1irOIdZ9<;kSf;$If-|nFxTlybqi6FQ0xw`"
    "dqel^jcJ?~dRD=%9%_~$%s&2Rt~rHLekL;?Iwo3*%&m}3t+ZQ${8!94gu*VA%0EJ36}O>K_c?%wwZc0a@{UE^?La3-S2$89urR{UbT*g8aHZXB"
    "9z<u4B@}vxFTcWsQgV#MOVKK;WtW*}@U{%TzP{D>Z+1iv3B2a?I>VL15+Kp%__lbaVh_0&($!QjS|2G&6(n2$j$Xq<+TzUEnl3I0jCbF*>;Wf_"
    "&W6W+#Q0B|NBYT%30q0DciWG1nLm_AGH2>*j^Wy(q1xDlCwJTy87{FLHc)@dD42FF*UGgHqf=C|Pr2aOeGV!*D6@&q#<b#RV}4ZHGWN;-;|bld"
    "Y>D8JKicP8tHvqRaw=Aj3rRY9{+5t@V_|9q4bD2!z!&#!_<fUcZ>X%V328Xj-Oe_VNyBoExmgHxCf<ka$mikGcsE<+@Ro9ZSV~$J)64qYzs?je"
    "42S869{2;Z1>8(#+V64UJiQ))E!l{P*Wup~&N11%31#yrZV@tF4<)6fucw@s^G$qQjE2|V5c>XZskTW=!>v+o!v-`v#HHI>BFEe?mS4J*YHgBg"
    "ErU-b^!3dqdb3hw>1s7QWNeqXa=gRT=OJ%}0;sK+SWvg}7Swwg#pfruIBM?L`3%$jIX3f>T&6l~O6<CY-5_8`+>^|<$>>j`tp1eWBs>P@s&XWZ"
    "4z;jBbIInT68hUOW9RzOGm1IO7uJ*P@<|(!M{=_UM2EnXdgykP=NXcaZWlEeT!oqgp;gIgmX+^k{rc*M^eVx;QK-?WccjLE6ed970w)mW0rRv1"
    "6=<OBO7i%6ii7Cn3K_ZSQ1x|ZC~kMpb0fNKApp&asjf71MVzMKd4eBWg`zH2JQzp<>}K#>yk%GFHb#fGSRst)_0n#0lyeU4BLwMhz1xt>2fAt@"
    "@fy7Qsy>@Px26JufTo{agbfU?vXDJy@S}o$@4xGvcjbh)wT%s<qbr0t{&UEJ`X2JZtC(kZibGNCw!Tkls)P>$2|uGW-~D9uq<A%BYD2uVHyP~z"
    "y~pU_l*%LbMVcg5b~eq=5K9W6IgI+@t10jGo!R_vHoFopmv%gUWvdHl(UGY4sjFq%Zi!vd{je(~m6NhBmWW+SM9&bADOtQW**$*_#qo!<JiOA~"
    "OKC9FKIETMVn{!H4%<V%UsKK5rE)HW=Bv;E#48r`D#g*-L;@Po3P=+15P{Td-@+lyVU?aou4`-QpvGiZ1*p1{Ppg~G;FQiC1h^dAFTRaL*V(gZ"
    "oIh!o#>{_+f=xOU6-6HFEDDj=nXBw88hRp!Db3G!T((kFbt8NrL?#~4L%LzUa7Mjru1PlCfi7r1UWEC-tDL7m;sonGy(awic;QVRNr%KRdQSOz"
    "R^dW087&oUhjx%upr9#<N3`keF2+VEt(BP9!9(nsE)@z!y3aDw2X@Twqnh5S01&xrbzt$>;FnZ^Z8P9qPRv8klGiTTan3TEce&b;_JJSg@o{LG"
    "D%Rj1vPfPyok*=CwYjAPL{`||md-pl*weNUB>R{O%kzSjyVPYb-<tfm5!NeL22DrD^&}wZ*jqCXI&bBRCbz<U(5)G3Vdal6IY_U<2F%k=eZuHu"
    "Tqd?R(qsPQalCEB)7{XkV0gO`eso3dDlvHP>7t7n=dRh3?&>6Ag5$Jj9%1_Ls!~Vq4gQQCj78<|^H)LRu;*r&NNyK@h~Cgy(|e3SPhLQ7MkKwU"
    "<J@ETy6MsljCyo`Ui^tS7lpHE&<C%XN*Vk<k@a3m<a3+9kKMHX5WO3{|9Q2V*AEY$o}LO1b7$;-EzA~ohx_b`JM5Czs;G65TAGAu&2a<EAWb_L"
    "%G-6=H{r?CD`UT~Z(NGs=g6E$nFeGg`ImAc)3>*C?~~u$eIvxN*pD!rEx+w9b#00)_sIg!7t<|ipOT4AmyjlpbjvMEj$_j}+n0TCZ}Sf}`yy_3"
    "|7G(p;mz)jPl4cOch?h9RL>S^h3r|RRrk9mA}uYlN8g}7{~_Yk?0Rk$dgp(BJpJ{g_p#qO8F0%q8Gz6Se(R%Q$j1w}t5q{%gmWuk1cq_7doCW4"
    "?Vjf25%|IbUkv0E(a%_CfH!RLMiCQi6@oHN1;k~F21c^RC<g!7JAP{#HN(Qcs`z!puZ>9Cu-OBNKX%H?MYc4#W3%^SHlXKR_b(yR_Sre#??CkL"
    "vp&BzS+V96OZY806?&)&Up3oewX(^|MG95y8Y`LQYK>VHAhv2qBhDi+lw(p9J^W=lCcTqft+JAB1K`*wABf8cmw?}?0$Itisz_^B%K(&%RR#@#"
    "kkw3rnzag}<_4fx!e_BoX0}x+lm9JbD3xp^C_7G>m4O1`vW0NXvRMfvQ~;=<3grsutCR^%#U#oqz`?3mZ<WfWN(E6?nW0WVTXu*Vi|SJ>QVIB}"
    "&^G`jvuLrhDbNs&#VWmq<{&pKR!!MTfSOf=of1BsGQDW#I4Gh>Z?2WCA~0AsQsWm?0YbSgG!$xJ7fs-|DL<MKZDl!CyNK#p<(jA@;6<Q7nhHJA"
    "><|@}L$sl?=n@MhQWsUwc4$fzZk4Fk)HX<8rmiGs%mA3^JM<;J%7<zJT(ZFy<)TA~izQT~?1-jws6|mI>SviYHAAgLO;oF(R+dSfRW>am4UJ}s"
    "?xr*~BH64FQC6)C7O`ampa+>$*wBz@-?B-ZU|A0JUKI_-YG^=WHDIX{ht+D;A`m*nay4SHS_RZqD<+^-lX?J+1m*;BqF*dlB_^#>WlNPJGT?vE"
    "XBWW%f`iag7Bz@nLfhe+c$@l%ARvv|WqO3KXjAD$a3A2*F!-i|?6N7ilo-Eg69IOG__kOi9xtMY!KW3fa}oWF^i|Xpzd!^?ndkv?0A8Uw+ZAey"
    "B8CECrnW0O#OXx`-3tgn%rS|7ixuMaVg>!m9E<v_SgBSVd{Y-AIn@hQBxWoFn`5JVG3EfTQVT#8cJN6YU#!yTz|aF}poywjtBRtCy^CeyM90Km"
    "pd_v@mWksW6O4zH7J39k65oRx96-QB_y!Ra3u0-^0uKffFq_2h4ww=pR)_(>;wC}B(-_Ufzcz6XAT&NmEFhO{Q?uE`cuti{r*Ti;4hbc+ESiVd"
    "n>jUNRGTv6w+2~IG;JX)gy=G9928BewN3qwG}L%bjTqahRnZ}~LyhOuXq?$-WylyvmoiELmqTJzX$Vv?KJi<HsBlWuIVAOvt3(6ADN(0EXqhAp"
    "sq>w(5OL)S(PmQTqYN66wHn&W!XSbyERmG6D#Y;)NI`mV57JbKxkyrCSYc2AXO)=FDbfIO95I?JBv?uOf(D0}*D6z2BbMrAi_u>O3&b8noY5qt"
    "yiq=4vh1xNgmSo~gRM|=9}G-P`0#zY&bFt?&&H_m<UOuP=^YiIAR$bP0}&i~ch>?q<N^T`0f`P-Nv#zS&SfS&+Bm@6>JAhxcVKW^m*@tEHX#$A"
    "Lsyoa!}KWd9CAB$K6V|}XHSua0`+78$F5-v0@Kpq@R(h&9y?3A-09{-Zrwd=ijO=kInKEHCexFo=WNJ&vYuk*J^>b5&t4q%+!J->@I;=X@IX6#"
    "9h|850=)4U4K7+crV>cHJm5?%mj?VJtwfe7r{kl@>A06PRu0`iY|Rr^Ml}3CWO^c6uKRR0%fvz(iQTXo%eIsaH@fx=b9g}Ky_Ci_Xf&Xj3|>T("
    "C8AgYW^aKx3KsR4AE-gH1kps=pxLyG2cq31_7H59Bd{HTs}a-*paK*XG~H29bxS#^tQ*-9s^Vl!9;_Bnk_5(;S&$1XO=s`*g8yahO_$or)L&jw"
    "DbKehJdc&r4oFlb31UW#hW9c!_+Kq=;Y*JtpC>vfeQLlXBXnD%Ka6H4!Go3rSwrTqN)ljUJS9yc4blvb%(|6LsF*GpA>J2Gr}P(#*#Zl(*~%AG"
    "2l#B6${w;J8zeb58EqpvqG?+Si#BeO0F=8~(Ua4XMn^_Dgl!}ivB3>*O;5)ULX&4QhLF<H58=i$8#M!*5N3<>ALgIE<zz`QlJ8t8dqnqALmglm"
    "f=qG4cIDhUy5JA>?LBhAmuCHfp8~fyht=_8F2{vrlK$<)J~WWVcKnWd+^qLR$yPb{R8a5T%C~MWqK?h*g3c1e39@Acx-ay)VOSfCddpGWAwa#C"
    "uCCV;8SEdXe+?Fc5Ro6fyDb8e#ujRi$Yb&ZN_!1nL2$m>#Oy-g4Cv5k(>b71wG^@uvJV`R*$6oZl@U4%<BA8CIL~^vUD$SqB=7^YMKnb5$P>&d"
    "-rZGsV$3SD*~9CLVf`l(b}6AaymZvt<IWN0K&M=%nb4{S0DR&XYSkV|r9tSGT09qqm?HBEpF3mTRTEOsC}WXYc&?^ICkM}97Ef(9saV>8DC&q4"
    "CPvIBSPf_5?#1-#6;`uPY9<M$*9o0m#`HR&V-6I5JsFCooeYVx<5zKBa3Icv=PjW6AW8{giGolI-y0LhJ^Nhi8kU}`KwHh79YzhwM0=>?yi|}m"
    "Y&44Q(g?f0C?XeJlK^zD-e^>VDQsb=o)?pnwj=}Yvg!B^X*Nqv6TP+|;35Dn1kfYzp~wEz`^J|taHd?dFPNtc8J)+;ZsyI-?#Zz~*g5tGH1-EO"
    "#{M8V_PeNdfHiEt!C@LP#)g-$(;M%^mGZRe@Nu^Crb1sKD;V#xZsX$RrQ5v2lv)`5MNZ6Bg~L14uNfo>C6k*ho1jHZN7z=REoKuy*V+p9w<jlM"
    "kq(EY;iQ6YNe=yp2X^tTktBD}dDmEl47X50ErY1wVEx3`?sS(X>RxnA;EeyEZP^KVVs4y4Q9aSGNK?ESuOA-13G)=;x;~LCYsK}oR$LwM{$~_$"
    "xyL<dIsenY7HSQMmcn&CAEWdCTrVe|e(nF7vP!XTq?Xf#go{QO#9Zhjn!#ES+XLf*Bq4d&izw&>nc0P;qnG7$DB7srs2~r=E^fv&jMyXwnai=n"
    "mSk$nTV`$~-^a|4=mhz6viimr{BoE563W#hyQOFI*dP4bqPOemiF|tXe#kyTKgXDu&YtGpa*28I%OT1z3MJCjkMMteTcpmu0N;eHwV&x{Y-XyJ"
    "Jhja>l&nub@95`=e*PxTDOxlp6R(mVSY!@ot89cVB5vqX$iSrEldT2cdGnhU@ejM$8UIPXF+z@iNAw~eZHlvRMA1hxxCSbkSzY{8@7&ivQu?h2"
    "72+2@l?0Nhg#c2q!9CCj%_NECHC}e4lQsTOs`Akz|KmCpIjqw_|2u~Qb89@ZUdE5O)+_YA@nlA!X2~*>5MCmEB?f5ZvuW}o5xTret_~*V3n!CH"
    "JXaHwG{Iw_x<-JKB{Sq>F}kkEJVUEUH|8ktOZ0e&`O+&yafgmwDOYmgSs<I)jxIJP!2)|+EJiO(u{}bJ0ZK2(N4$XFP*|tFotuWHjV!uUfl05Z"
    "BeYV15(RElpiF^*sX|y4EX5YoQZCg=8CFd3=V|Y>z7hUXqrM+}Jn5eZuoVX%pTFw{+vF5!$0PqZ?esq0sGQJGXNyn%&BO8t>57!ti6`!zBI(J;"
    "@J=z}E9xfkDCyCe9_+;wNkgulisHOjl~Hy&su{#Mb^KV2Y#by{<U>?T&bwY5a3iQ4zr6e)*?6*?V*w&l#$*Z?-8U+H#xf!f69~m6wW)u*Y6JnX"
    "+DOJVGjUsXDb+Y^IJQYC9%mTz^npLK$LY71m$@nKyKHSj(sUrbpy@o3qj*ExkmCffN#B&b^Ufr;A(7TAJO)z;^EHTm<BVaYa|RtQobP@kmif(W"
    ")bIn<aBz)8#&2o~zMz8;i+3ySH%ywyR%0SwM*ba$j5y$<00aenkp;1-3QtS{utUJ-01!j*%@jC3noSBGMKSewIcB=#6DX519GVGE<fxipcGXps"
    "TEtAKR41PODTa`qbu&X6N9tK=MQKnsFIBg{sj6h$=$_#Rt$KlJnXr?q+>7wEK#==FVLywk2Vdz{?RR07`-i3!7LODbNIqzz7+_;^gYr%DWZb~b"
    "+CMzD-x-|dtJP91Z|&=a<;q*EmVZrFpSAtYv9qs3UnO-_gT_#X_H9=nVQlLK!AcOciWIB{!ODwwU6TRBQ?mdYyv8>Np<<@ZW^dR*$QGE?PhVaJ"
    "g<q!_dpDiqJ#o~hKwF#$QA}1(Y(&>BO{p2HTOEV9)wm$j50bghw!C}eK}q>RTC#LVvyam7(O<`6RhL-i>yhqeL3cYAx?2~EOTmlyKX*a8jl3kc"
    "*3yMS`&0VsAh9rTv*sL{H}mv<TV_2%Hi90pIu&^yjB;VA$%3uzV0$~*kp_h@Vr6beAHl61aC-+FC150atjC^>wQ1ZNA25T{aFoEoo68!R)Rn6K"
    ";LQb&@gv@l<(V&Ms{Fs~*d?Sc7>1&|iXlasAi%bD)>Q$5`sRtof?QrhK6uf}<V4&fBXz&$UO=dv2wfkV{z)iNPy(s>XQJQ}{YMO|R>Sjkb}{_+"
    "nB6fDUmz@`$nrvKDlN!^Z#n~|#$Dc0V+4{8byV3DYhTEv8SC+sPyt<$`0O<=0!1`$)wNy&)3jF*&8J<U@q0R>x6Q<XE}NfQtS277Z+pDwMdu0p"
    "1qIb}@!mps6=#bDzp&YA!Dk*@F8J63Y_i~IHhWy~K80=;{2WsmU>5tj;3wpZoZgie^v@Rj-e#W{{4RC^Wxe<b9|6$|YClR%XM$qsA1Hmy-TgmR"
    "*r!E+(OcZD$#>>bwd|gFeCE^aaXCXT3zpUP|9aQ&)qnYO?wrU)p%$E$WWU4=7r)RFLjUD)w)%yxkWOwV{&*is3$(Z^UM$i{jZ1ONOC77Anaf+y"
    "*$VnvFW9~KSS{EG@$q%Rj>X4f!Q@JRxuA0uV$Hu`@5IOF1$z)5vjsa9AEO1Gp`fpu1)Zb7$K!%dQqb4!f}M+xhlQJXasQr9z_B~vXVP2xxz0W$"
    "6PyG7PG_fa=m+*dPmIPO&vZ~MnPh1K@q3-!#li0h{7lPix_1LLKbc8q@8jV+@=y^kg^7~aiA?0%UHb2hU{sZ3+2VaVD2g$4Lw6Q5@k;ml;U?%x"
    "{v;eh#<lb-K%@_|OD3-$@#&%<7YeK&EdQZd_0t9?K(@Ir16YjKo5|Q&d3QJ7dNsrRIQc|bV#LvlwBCcb4Jn@!q!S5j4S7Qz>vA)rLOZ)--uAS$"
    "E>HAGb46=?dyDZM^1Zmm@FcDcYg6uH7FlS%;&jfZp`Z?6%^5uk!h_(hB7^5W6v^sl@kkUdUKO2&7{#U5wI0{jI*+TWIO?R0>FA=EKs1wW^x#tJ"
    "?R35T96xF$Z-FIC6N%{V+|T0ofj^P}V=IssblUFp_Ex%52_aoSbo>!=NZ|HEa7dr{BK9cbqpv+h=f}j%{VV7cS^%`n;!6T%k*Zlv!fY}ICqa(>"
    "I<^Y^&TqeA&}#ei0f_?8U+*qX1c*K)==NcCBS850MS`dz0z@AYM2d7<%(XG;C|meS2!^o*DJ4!(pJN(yY_!~-C3L!g5`GCLiKi$sTJ#50B{Ekj"
    "^T9ztULwx2DN+y4b|<3B0wo=uE*r(bB=oFS{#IE&DQQ*fS5fbT`K_`BCCL^TuHwBFF99h8*(uY|>hoguv@dq+#{T#hYRXTa*N^`YQhh?0XtID@"
    "e+2^m9I7h!Ts1djx9Q&Ri8i`Sl}ObMj;N=|V3b97b;A0=2)6{TLSCfPqA^ZIx+=SRl_&HD3;xwFMAH-hv|wWa`^)>PI(r-#!GHPPiYFZ`7yz+!"
    "BCMJNDA?)f9_kuFCXfEvVm61`Fo9tG-D2NwZv3SbwDs@8b3lF1d}Y^zZx5r{w6L1Vbs0qBFo@rm$@gDhb(Hg}eSg*6|N1|~@cB;"
)

if __name__ == "__main__":
    main()
