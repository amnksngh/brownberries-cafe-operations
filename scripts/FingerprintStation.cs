using System;
using System.IO;
using System.Net;
using System.Text;
using System.Linq;
using System.Drawing;
using System.Windows.Forms;
using System.Threading.Tasks;
using System.Diagnostics;
using System.Security.Cryptography;
using System.Web.Script.Serialization;
using MANTRA;

class Station : Form {
    class Record {
        public int uid { get; set; }
        public string key { get; set; }
        public string name { get; set; }
        public string time { get; set; }
        public string action { get; set; }
        public byte[] print { get; set; }
        public override string ToString(){ return name+"  #"+uid; }
    }
    readonly JavaScriptSerializer json = new JavaScriptSerializer();
    readonly string root, url;
    readonly ComboBox staff = new ComboBox { DropDownStyle=ComboBoxStyle.DropDownList };
    readonly TextBox code = new TextBox { UseSystemPasswordChar=true, MaxLength=16 };
    readonly Label status = new Label();
    readonly MFS100 reader = new MFS100();
    Record Call(string action, string secret){
        var req=(HttpWebRequest)WebRequest.Create(url+"/cafe/staff/fingerprint/station/"+action);
        req.AllowAutoRedirect=false;
        req.Proxy=null;
        req.Method="POST";
        req.Timeout=10000;
        req.ContentType="application/json";
        req.Headers["Authorization"]="Bearer "+secret;
        using(var output=req.GetRequestStream()) output.Write(new byte[]{123,125},0,2);
        try {
            using(var response=(HttpWebResponse)req.GetResponse())
            using(var input=new StreamReader(response.GetResponseStream())){
                if(response.StatusCode!=HttpStatusCode.OK) throw new Exception("Unexpected server response.");
                return json.Deserialize<Record>(input.ReadToEnd());
            }
        } catch(WebException ex){
            using(var res=ex.Response as HttpWebResponse){
                if(res!=null && res.StatusCode==HttpStatusCode.Conflict)
                    throw new Exception("No change. Check the last punch and wait at least 20 seconds.");
                if(res!=null && res.StatusCode==HttpStatusCode.Forbidden)
                    throw new Exception("Invalid code, inactive employee or revoked registration.");
                throw new Exception("No confirmation. Check the online register before trying again.");
            }
        }
    }
    void ShowStatus(string text){status.Text=text;status.Refresh();}
    void Check(int err){if(err!=0) throw new Exception("MFS100 "+err+": "+reader.GetErrorMsg(err));}
    bool busy, cancelled;
    readonly Button mode = new Button();
    bool listening, closing;
    void ShowManual(bool manual){
        foreach(Control c in Controls)
            if(c!=mode && c!=status && c!=cancel)c.Visible=manual;
        mode.Text=manual ? "Resume automatic attendance" : "Pause for registration or manual attendance";
        status.SetBounds(24,manual?198:105,440,manual?53:150);
        status.TextAlign=manual?ContentAlignment.MiddleLeft:ContentAlignment.MiddleCenter;
        status.Font=manual?Font:automaticFont;
        status.ForeColor=Color.FromArgb(35,83,68);
        ClientSize=new Size(490,manual?530:330);
        mode.SetBounds(24,manual?466:265,440,42);
        banner.Visible=true;
        ShowStatus(manual?"Automatic attendance paused.":"Starting scanner...");
    }
    readonly Font automaticFont=new Font("Segoe UI",15,FontStyle.Bold);
    readonly Label banner=new Label();
    static Record Identify(Record[] records,Func<Record,bool> matches){
        var found=records.Where(matches).Take(2).ToArray();
        if(found.Length==0)throw new Exception("Finger not recognized. Lift and try again.");
        if(found.Length!=1)throw new Exception("Multiple matches. Ask an admin to check registration.");
        return found[0];
    }
    async Task Listen(){
        if(busy || listening)return;
        if(staff.Items.Count==0){ShowManual(true);ShowStatus("Register an employee first.");return;}
        listening=true;busy=true;
        ShowManual(false);
        var records=staff.Items.Cast<Record>().ToArray();
        bool initialized=false;
        try{
            Check(reader.Init());initialized=true;
            bool held=true;
            int empty=0;
            ShowStatus("Clear the scanner to start");
            while(listening){
                await Task.Delay(160);
                if(!listening)break;
                FingerData data=new FingerData();
                int err=await Task.Run(()=>reader.AutoCapture(ref data,1500,false,true));
                if(!listening)break;
                if(err==-1324 || err==-1140){
                    if(held && ++empty>=2){
                        held=false;
                        if(Text=="Brownberries | MFS100")Text="Brownberries | MFS100 - Ready";
                        ShowStatus("Ready\nPlace your finger on the scanner");
                    }
                    continue;
                }
                Check(err);
                empty=0;
                if(held)continue;
                if(data.Quality<60 || data.ISOTemplate==null || data.ISOTemplate.Length==0){
                    ShowStatus("Hold your finger flat on the glass");continue;
                }
                held=true;
                try{
                    var match=Identify(records,r=>Match(r.print,data.ISOTemplate));
                    ShowStatus("Recording attendance...");
                    var result=await Task.Run(()=>Call("auto",match.key));
                    if(result.uid!=match.uid || (result.action!="in" && result.action!="out"))
                        throw new Exception("Unexpected response. Verify the register.");
                    ShowStatus(result.name+"\n"+(result.action=="in"?"CHECKED IN":"CHECKED OUT")+"\n"+result.time+"\nLift your finger");
                    System.Media.SystemSounds.Asterisk.Play();
                }catch(Exception ex){ShowStatus(ex.Message);}
                await Task.Delay(1500);
            }
        }catch(Exception ex){Note("Automatic reader error",ex.HResult);MessageBox.Show(this,ex.Message);}
        finally{
            if(initialized)reader.Uninit();
            busy=false;listening=false;mode.Enabled=true;
            Text="Brownberries | MFS100";
            if(closing)Close();else ShowManual(true);
        }
    }
    readonly Button cancel=new Button {Text="Cancel scan",Visible=false};
    void Note(string step,int result){
        try {
            var path=Path.Combine(root,"scanner.log");
            if(File.Exists(path) && new FileInfo(path).Length>131072)File.Delete(path);
            File.AppendAllText(path,DateTime.Now.ToString("s")+" "+step+" "+result+Environment.NewLine);
        } catch(IOException){} catch(UnauthorizedAccessException){}
    }
    async Task<byte[]> Scan(string step,int seconds=25){
        var timer=Stopwatch.StartNew();
        int result=0, attempts=0;
        string hint="Place the pad of your finger flat on the glass.";
        cancel.Visible=true;
        try {
            while(timer.Elapsed.TotalSeconds<seconds){
                ShowStatus(step+"   |   "+(seconds-(int)timer.Elapsed.TotalSeconds)+"s left\n"+hint);
                await Task.Delay(130);
                if(cancelled)throw new OperationCanceledException("Scan cancelled.");
                FingerData data=new FingerData();
                // The reader may return -1324 long before the requested timeout.
                result=reader.AutoCapture(ref data,1500,false,true);
                attempts++;
                if(result==-1324 || result==-1140)continue;
                if(result!=0){Note(step,result);Check(result);}
                if(data.Quality>=60 && data.ISOTemplate!=null && data.ISOTemplate.Length>0){
                    Note(step,0);
                    return (byte[])data.ISOTemplate.Clone();
                }
                hint="Adjust finger pressure and hold still. Retrying...";
            }
            Note(step+" timeout attempts="+attempts,result);
            throw new TimeoutException(step+" timed out. Clean the glass and retry.");
        } finally { cancel.Visible=false; }
    }
    bool Match(byte[] a, byte[] b){
        int score=0;
        Check(reader.MatchISO(a,b,ref score));
        return score>=1400;
    }
    string FileFor(Record r){return Path.Combine(root,r.uid+".bin");}
    void LoadStaff(){
        staff.Items.Clear();
        foreach(var path in Directory.GetFiles(root,"*.bin")){
            var raw=ProtectedData.Unprotect(File.ReadAllBytes(path),null,DataProtectionScope.CurrentUser);
            staff.Items.Add(json.Deserialize<Record>(Encoding.UTF8.GetString(raw)));
        }
    }
    async Task Enroll(){
        string pin=code.Text.Trim().ToUpperInvariant();
        if(pin.Length!=16) throw new Exception("Enter the admin registration code.");
        var user=Call("identify",pin);
        if(MessageBox.Show(this,"Register "+user+" with their permission? Existing access will be replaced.\n\nPlace the finger on the glass, then click Yes.",
            "Confirm identity",MessageBoxButtons.YesNo)!=DialogResult.Yes)return;
        var first=await Scan("First scan (1 of 2)");
        foreach(Record other in staff.Items)
            if(other.uid!=user.uid && Match(first,other.print))throw new Exception("Finger already registered to another employee.");
        for(;;){
            ShowStatus("First scan complete. Lift your finger.");
            if(MessageBox.Show(this,"Lift your finger. Place the same finger back on the glass, then click OK.",
                "Second scan",MessageBoxButtons.OKCancel)!=DialogResult.OK)return;
            try{
                if(Match(first,await Scan("Confirm finger (2 of 2)")))break;
                ShowStatus("The two scans did not match.");
            } catch(TimeoutException ex){ShowStatus(ex.Message);}
            if(MessageBox.Show(this,"Retry the second scan with the same finger?","Confirm fingerprint",
                MessageBoxButtons.RetryCancel)!=DialogResult.Retry)return;
        }
        var entry=Call("enroll",pin);
        code.Clear();
        if(entry.uid!=user.uid || String.IsNullOrEmpty(entry.key))throw new Exception("Registration failed.");
        entry.print=first;
        string file=FileFor(entry);
        File.WriteAllBytes(file+".tmp",ProtectedData.Protect(Encoding.UTF8.GetBytes(json.Serialize(entry)),null,DataProtectionScope.CurrentUser));
        if(File.Exists(file))File.Replace(file+".tmp",file,null);else File.Move(file+".tmp",file);
        LoadStaff();
        ShowStatus("Registered "+entry);
    }
    async Task Run(string action){
        var selected=staff.SelectedItem as Record;
        if(action!="enroll" && selected==null)throw new Exception("Choose your name first.");
        if(action=="remove"){
            if(Call("status",selected.key).uid!=0)throw new Exception("Ask an admin to revoke this registration first.");
            if(MessageBox.Show("Remove local record for "+selected+"? Revoke in the portal first.",
                "Remove from this PC",MessageBoxButtons.YesNo)!=DialogResult.Yes)return;
            File.Delete(FileFor(selected));LoadStaff();ShowStatus("Local record removed.");return;
        }
        Check(reader.Init());
        try {
            if(action=="enroll"){await Enroll();return;}
            if(!Match(selected.print,await Scan("Check "+action)))throw new Exception("Fingerprint mismatch. No punch sent.");
            var result=Call(action,selected.key);
            ShowStatus(result.name+"  |  "+action.ToUpperInvariant()+"  |  "+result.time);
            staff.SelectedIndex=-1;
        } finally {reader.Uninit();}
    }
    void Place(Control c,int y,int h){
        c.SetBounds(24,y,440,h); Controls.Add(c);
    }
    void ButtonFor(string title,string act,int y){
        var btn=new Button {Text=title,BackColor=Color.FromArgb(35,83,68),ForeColor=Color.White,FlatStyle=FlatStyle.Flat};
        btn.Click+=async delegate {
            if(busy)return;
            busy=true;cancelled=false;
            foreach(Control c in Controls)if(c!=cancel && c!=status)c.Enabled=false;
            try {await Run(act);}
            catch(Exception ex){ShowStatus(ex.Message);}
            finally {busy=false;foreach(Control c in Controls)c.Enabled=true;if(closing)Close();}
        };
        Place(btn,y,40);
    }
    Station(bool local){
        url=local?"http://127.0.0.1:5058":"https://brownberriescafe.com";
        root=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"Brownberries","Fingerprint",local?"preview":"live");
        Directory.CreateDirectory(root);
        Text="Brownberries | MFS100";
        Font=new Font("Segoe UI",11);
        ClientSize=new Size(490,500);
        StartPosition=FormStartPosition.CenterScreen;
        FormBorderStyle=FormBorderStyle.FixedDialog;
        MaximizeBox=false;
        banner.Text=local?"Brownberries  /  Attendance  /  LOCAL TEST":"Brownberries  /  Staff attendance";
        Place(banner,20,30);
        Place(mode,466,42);
        mode.Click+=async delegate {
            if(listening){listening=false;mode.Enabled=false;}
            else await Listen();
        };
        Place(staff,58,35);
        ButtonFor("Check in","in",100);
        ButtonFor("Check out","out",150);
        Place(status,198,53);
        Place(cancel,248,28);
        cancel.Click+=delegate {cancelled=true;};
        FormClosing+=delegate(object sender,FormClosingEventArgs e){
            if(busy){cancelled=true;closing=true;listening=false;e.Cancel=true;}
        };
        Place(new Label{Text="Registration code from Staff Management"},276,28);
        Place(code,308,32);code.Width=310;
        var paste=new Button {Text="Paste code"};
        paste.SetBounds(342,305,122,34);
        paste.Click+=delegate {
            try {
                string text=Clipboard.GetText().Trim();
                if(!System.Text.RegularExpressions.Regex.IsMatch(text,"^[A-Fa-f0-9]{16}$")){
                    ShowStatus("Copy the latest 16-character registration code first.");return;
                }
                code.Text=text;ShowStatus("Ready. Click Register fingerprint.");
            } catch(System.Runtime.InteropServices.ExternalException){ShowStatus("Clipboard busy. Try Ctrl+V.");}
        };
        Controls.Add(paste);
        ButtonFor("Register fingerprint","enroll",352);
        ButtonFor("Remove selected local record","remove",404);
        LoadStaff();
        ShowManual(true);
    }
    [STAThread] static void Main(string[] args){
        ServicePointManager.SecurityProtocol=SecurityProtocolType.Tls12;
        Application.EnableVisualStyles();
        try{
            var form=new Station(!args.Contains("--live"));
            if(args.Contains("--test-wait")){
                form.Shown+=async delegate {
                    try{
                        form.Check(form.reader.Init());
                        await form.Scan("Empty reader test",4);
                        Environment.ExitCode=2;
                    }catch(TimeoutException){Environment.ExitCode=0;}
                    catch(Exception){Environment.ExitCode=1;}
                    finally {form.reader.Uninit();form.Close();}
                };
            }
            if(args.Contains("--probe")){
                var sample=new Record {uid=42,print=new byte[]{1,2,3}};
                var records=new[]{sample,new Record{uid=99}};
                if(Identify(records,r=>r.uid==99).uid!=99)throw new Exception();
                foreach(bool all in new[]{false,true}){
                    bool denied=false;
                    try{Identify(records,r=>all);}catch(Exception){denied=true;}
                    if(!denied)throw new Exception();
                }
                var decoded=form.json.Deserialize<Record>(form.json.Serialize(sample));
                if(decoded.uid!=42 || !decoded.print.SequenceEqual(sample.print))throw new Exception();
                form.Check(form.reader.Init());form.Check(form.reader.Uninit());return;
            }
            if(!args.Contains("--test-wait"))form.Shown+=async delegate {await form.Listen();};
            Application.Run(form);
        } catch(Exception e){Environment.ExitCode=1;if(!args.Contains("--probe"))MessageBox.Show(e.Message);}
    }
}
